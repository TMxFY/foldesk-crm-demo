#!/usr/bin/env python3
"""Every buyer X query, competitor comments, and one subreddit per evening.

X runs the full buyer list (7-day window), not one phrase of nine. Reddit
still rotates one theme a night. People go into the same enrich -> Jev ->
sheet path. Reddit authors with neither a site nor X are dropped here.
Clippers are dropped before that path. A missing CLI or a failed call writes
nothing and does not fail the Telegram batch.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, wait
import contextlib
import copy
import hashlib
import inspect
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from leadgen.treg_client import call, call_status
except ImportError:
    try:
        from treg_client import call, call_status
    except ImportError:
        from scripts.treg_client import call, call_status

try:
    from leadgen.supply_side import is_supply_side
except ImportError:
    try:
        from supply_side import is_supply_side
    except ImportError:
        from scripts.supply_side import is_supply_side

try:
    from leadgen.monid_client import check_monid_ready
except ImportError:
    try:
        from monid_client import check_monid_ready
    except ImportError:
        from scripts.monid_client import check_monid_ready

try:
    from leadgen.monid_free_social import (
        _parse_epoch_seconds,
        is_monid_free_enabled,
        search_reddit_anyapi,
        search_x_free,
        search_x_replies_free,
    )
except ImportError:
    try:
        from monid_free_social import (
            _parse_epoch_seconds,
            is_monid_free_enabled,
            search_reddit_anyapi,
            search_x_free,
            search_x_replies_free,
        )
    except ImportError:
        from scripts.monid_free_social import (
            _parse_epoch_seconds,
            is_monid_free_enabled,
            search_reddit_anyapi,
            search_x_free,
            search_x_replies_free,
        )

try:
    from leadgen.budget_guard import check_and_reserve_budget, record_enrichment_spend
except ImportError:
    try:
        from budget_guard import check_and_reserve_budget, record_enrichment_spend
    except ImportError:
        from scripts.budget_guard import check_and_reserve_budget, record_enrichment_spend

DEFAULT_MAX_POST_AGE_DAYS = 60

# Reddit stays a single theme inside one subreddit: multi-word search is fuzzy.
# X no longer rotates; buyer_queries() is the whole list every night.
REDDIT_ROTATION = (
    ("SaaS", "UGC"),
    ("startups", "launched"),
    ("microsaas", "ads"),
    ("propfirm", "challenge"),
    ("buildinpublic", "build"),
    ("marketing", "creative"),
    ("Entrepreneur", "growing"),
    ("PaidSocial", "scaling"),
    ("artificial", "agent"),
    ("ecommerce", "UGC"),
    ("shopify", "ads"),
    ("musicmarketing", "label"),
)
# No bare -clipper: "looking for clippers" is a buyer.
_X_NOISE_EXCLUSIONS = '-"for hire" -"available for" -"dm for" -"airdrop" -"giveaway" -"jam track"'
_BUYER_CORE = tuple(
    f"{q} {_X_NOISE_EXCLUSIONS}"
    for q in (
        '"looking for clippers" OR "hiring clippers" OR "need clippers" -portfolio -"no followers needed"',
        '"content rewards" OR "paying clippers" OR "pay per view" (course OR students OR community OR skool OR whop)',
        '"looking for" (UGC OR "short form" OR "video editor") (course OR students OR community OR saas OR "prop firm") -portfolio',
        '("my students" OR "my cohort" OR "my community") ("short form" OR tiktok OR reels OR ugc) -portfolio',
        '"looking for" "UGC creators" -portfolio -"open to work"',
        '"hiring" "UGC creators" -portfolio -"open to work"',
        '"need AI UGC" -portfolio -"open to work"',
        '"scaling paid social" -portfolio -"open to work"',
        '"need more creatives" -portfolio -"open to work"',
        '"hiring content creator" -portfolio -"open to work"',
    )
)

_STRONG_DEMAND = re.compile(
    r"looking for.{0,40}\bugc creators?\b|"
    r"hiring.{0,40}\bugc creators?\b|"
    r"\bneed\b.{0,40}\b(?:ai ugc|ugc creators?)\b|"
    r"\b(?:scaling|scale)\b.{0,40}\bpaid social\b|"
    r"\bneed more creatives\b|"
    r"\bhiring\b.{0,40}\bcontent creators?\b",
    re.I,
)
_COMMENT_BUYER_SIGNAL = re.compile(
    r"\b(?:my|our)\s+(?:app|saas|course|students|cohort|community|brand|product|store|shop|game|studio|company|team|ads|videos|launch|campaigns?|clients?)\b|"
    r"\b(?:looking for|hiring|we need\s+(?:ugc|clippers?|creatives?|videos?|ads?|editors?|traffic|views|content)|need clippers|pay per view|paying clippers|we pay)\b",
    re.I,
)
# Separate from clipper queries: only these rows are marked and noise-filtered.
_GROW_CORE = (
    '"we acquire and grow" roblox',
    '"acquisition studio" (roblox OR fortnite OR UEFN)',
    '"we buy and grow" (roblox OR "fortnite maps")',
)
# Vlad segments. Casino words stay exclusions, not the thing we search for.
_LARGE_CORE = (
    '(roblox OR fortnite) (studio OR "user acquisition" OR game) -portfolio -casino -slots',
    '("record label" OR "music label") (artist OR single) (tiktok OR reels) -portfolio',
    '("gta 6" OR fivem OR "gta rp") (server OR map OR roleplay) -portfolio',
    '("looking for UGC" OR "hiring UGC") (skincare OR cosmetics OR supplement OR vitamin) -portfolio',
    '("tiktok shop") (supplement OR skincare OR cosmetics) (brand OR founder) -portfolio',
    '("record label") ("looking for" OR hiring) ("short form" OR ugc OR editor) -portfolio',
    '(fivem OR "gta rp") (server) (tiktok OR trailer OR "short form") -portfolio',
)
_CLASSIC_CORE = tuple(
    f"{q} {_X_NOISE_EXCLUSIONS}"
    for q in (
        '(supplement OR vitamin OR cosmetics OR skincare) (founder OR brand) (tiktok OR ugc) -portfolio',
        '("fitness app" OR "health app" OR "productivity app") (founder OR launched) -portfolio',
        '(astrology OR "fitness course") (ebook OR course OR guide) (tiktok OR ugc) -portfolio',
        '("household" OR detergent OR "cleaning brand") (founder OR brand) (tiktok OR ugc) -portfolio',
        '("make money" OR "side income") (course OR ebook OR guide) (tiktok OR founder) -portfolio -"open to work"',
    )
)
_ARABIC_GCC_BUYER_QUERIES = (
    '("صانع محتوى" OR "صناع محتوى" OR "مطلوب UGC") (براند OR متجر OR عطور OR عيادة) lang:ar',
    '("تيك توك" OR "سناب شات") ("نبحث عن" OR "مطلوب") (اعلانات OR محتوى OR تسويق) lang:ar',
    '("عيادة تجميل" OR "عيادة أسنان" OR "عيادات") (الرياض OR دبي OR جدة) (تيك توك OR ريلز OR محتوى) lang:ar',
    '("متجر سلة" OR "براند سعودي" OR "عطور") (تسويق OR اعلانات OR مبيعات) lang:ar',
    '("UGC" OR "short form" OR "TikTok") (Dubai OR Riyadh OR Saudi OR GCC) (brand OR clinic OR app) -portfolio -"open to work" lang:en',
)

_SOCIAL_NOISE_RE = re.compile(
    r"(?:"
    r"\[for\s*hire\]|\bfor\s+hire\b|\bavailable\s+for\s+(?:hire|work|projects?|gigs?|editing|clipping|ugc|va)\b|"
    r"\bopen\s+to\s+work\b|\bseeking\s+(?:a\s+)?(?:job|role|position|work|clients?|gigs?)\b|"
    r"\blooking\s+for\s+(?:a\s+)?(?:job|work|remote\s+(?:job|work|role)|clients?|va\s+role)\b|"
    r"\b(?:dm|message)\s+(?:me\s+)?for\s+(?:rates?|pricing|portfolio|promo|collabs?|work|services?|editing|ugc)\b|"
    r"\bvirtual\s+assistant\s+(?:for\s+hire|available|looking\s+for|here)\b|\bhire\s+me\b|"
    r"\b(?:i['’]?m|i\s+am)\s+(?:a\s+|an\s+)?(?:va|virtual\s+assistant|ugc\s+creator|video\s+editor|clipper)\b|"
    r"\bjam\s+tracks?\b|\bfortnite\s+festival\b|\b(?:custom|ranked|arena)\s+(?:matchmaking|lobby|scrims?)\b|"
    r"\blooking\s+for\s+(?:a\s+)?(?:duo|trio|squad|teammates?|4th|5th)\b|"
    r"\bdrop\s+your\s+(?:epic|gamertag|psn|riot\s*id)\b|\b(?:v-?bucks|robux)\s+(?:giveaway|free|codes?)\b|"
    r"\b(?:blox\s+fruits|adopt\s+me|minecraft\s+smp)\b|"
    r"\b(?:giveaway|airdrop)s?\b|\bwl\s+giveaway\b|\bfree\s+mint\b|"
    r"\b(?:like|rt|repost|retweet)\s*(?:&|and|\+)\s*(?:follow|rt|repost|comment|tag)\b|"
    r"\btag\s+\d+\s+friends\b|\bdrop\s+your\s+(?:wallet|sol|eth|btc|ton|address)\b|"
    r"\bclaim\s+your\s+(?:airdrop|prize|tokens?|usdt)\b"
    r")",
    re.I,
)


def is_social_noise_post(text: str, bio: str = "") -> bool:
    """Drop obvious VA/job-seeker, gaming-match, and giveaway/airdrop spam before emitting JSONL rows."""
    blob = f"{text or ''} {bio or ''}".strip()
    if not blob:
        return False
    return _SOCIAL_NOISE_RE.search(blob) is not None
_NICHE_OK = re.compile(
    r"\broblox\b|\bfortnite\b|\buefn\b|mobile game|creative producer",
    re.I,
)
_OFF_NICHE = re.compile(
    r"\bftl\b|\blogistics\b|\bfreight\b|\btrucking\b|\btrucks?\b|"
    r"фур|gold watch|\brolex\b|whatsapp ceo",
    re.I,
)
# Queries and BRAND_HANDLES share this list so a brand reply cannot become a lead.
COMMENT_ACCOUNTS = (
    "Pamba_ai",
    "karolzdeb",
    "UseFastlane",
    "gauravsbuilding",
    "arcads_ai",
    "rom1trs",
    "Creatify_AI",
    "makeugc",
    "FynCas",
    "triplewhale",
    "motionapp",
    "foreplay_co",
    "billo_app",
    "insense_pro",
    "revenuecat",
    "superwall",
    "kalodata_us",
)
BRAND_HANDLES = {handle.casefold() for handle in COMMENT_ACCOUNTS}
X_QUERY_CAP = 60
X_COMMENT_CAP = 50
COMMENT_LIMIT = 30
# Nine accounts times three posts would blow the night. One newest post with replies.
POSTS_PER_BRAND = 1
SEEN_DAYS = 90
SKIP_HOSTS = {
    "t.me", "telegram.me", "google.com", "bit.ly", "tinyurl.com", "linktr.ee",
    "producthunt.com", "linkedin.com", "twitter.com", "x.com", "youtube.com",
    "youtu.be", "instagram.com", "facebook.com", "reddit.com", "redd.it",
    "github.com", "notion.so", "notion.site", "medium.com",
    "t.co", "buff.ly", "ow.ly", "cutt.ly", "rb.gy", "lnkd.in",
    "clck.ru", "is.gd", "shorturl.at", "gumroad.com", "skool.com", "patreon.com",
    "stan.store", "taplink.cc", "whop.com", "apps.whop.com", "bento.me",
    "bio.site", "campsite.bio", "roblox.com", "apps.shopify.com", "store.steampowered.com",
}
X_NOISE = {"home", "search", "explore", "i", "share", "intent", "hashtag", "compose"}
REDDIT_NOISE = {"automoderator", "deleted", "removed", "none", "[deleted]"}
URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+")
X_RE = re.compile(
    r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})(?:[/?#]|$)",
    re.I,
)


def rotation_for(day: date) -> tuple[str, str]:
    return REDDIT_ROTATION[day.toordinal() % len(REDDIT_ROTATION)]


def buyer_queries(day: date, *, market_profile: str = "global") -> list[str]:
    """Every buyer query for this night, with a 7-day window. Not a rotation."""
    since = (day - timedelta(days=7)).isoformat()
    base = [
        f"{query} lang:en since:{since}"
        for query in (*_BUYER_CORE, *_GROW_CORE, *_LARGE_CORE, *_CLASSIC_CORE)
    ]
    if str(market_profile or "global").strip().lower() == "gcc_december":
        gcc = [f"{query} since:{since}" for query in _ARABIC_GCC_BUYER_QUERIES]
        return [*gcc, *base]
    return base


def off_niche(text: str) -> bool:
    """True for freight, trucking, and watch spam. A named game keeps the text."""
    blob = text or ""
    if _NICHE_OK.search(blob):
        return False
    return _OFF_NICHE.search(blob) is not None


def comment_post_queries(day: date) -> tuple[str, ...]:
    """One fresh-post search per comment account. Not two hardcoded strings."""
    since = (day - timedelta(days=7)).isoformat()
    tail = f"-filter:replies lang:en since:{since}"
    return tuple(f"from:{handle} {tail}" for handle in COMMENT_ACCOUNTS)


def strip_operators(query: str) -> str:
    """Drop since/from/lang/minus-words so a 400 can be retried as plain text."""
    text = re.sub(r'-"[^"]*"', " ", query)
    text = re.sub(
        r"(?<!\w)(?:since|until|from|lang|filter|min_faves|min_retweets|min_replies|-filter):[^\s]+",
        " ",
        text,
        flags=re.I,
    )
    text = re.sub(r"(?<![\w:])-[\w][\w-]*", " ", text)
    text = text.replace("(", " ").replace(")", " ")
    return re.sub(r"\s+", " ", text).strip()


def _minus_terms(query: str) -> list[str]:
    quoted = re.findall(r'-"([^"]+)"', query)
    words = re.findall(r"(?<![\w:])-([A-Za-z][\w-]*)", query)
    skip = {"filter", "is", "has"}
    return [term.casefold() for term in quoted + words if term.casefold() not in skip]


def _since_epoch(query: str) -> int | None:
    match = re.search(r"since:(\d{4}-\d{2}-\d{2})", query)
    if not match:
        return None
    day = date.fromisoformat(match.group(1))
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())


def fresh_seen(seen: dict[str, str], day: date, keep_days: int = SEEN_DAYS) -> dict[str, str]:
    cutoff = day - timedelta(days=keep_days)
    kept: dict[str, str] = {}
    for key, raw in seen.items():
        try:
            seen_on = date.fromisoformat(str(raw)[:10])
        except ValueError:
            continue
        if seen_on >= cutoff:
            kept[str(key)] = seen_on.isoformat()
    return kept


def _resolve_budget_db_path() -> Path | None:
    for env_key in ("CRMTG_DB_PATH", "CRMTG_DB"):
        env_db = os.getenv(env_key, "").strip()
        if env_db:
            p = Path(env_db).expanduser()
            return p if p.is_file() else None
    try:
        from app.db import DEFAULT_DB
        p = Path(DEFAULT_DB)
        return p if p.is_file() else None
    except Exception as exc:
        logging.getLogger(__name__).warning("failed to resolve default budget db path: %s", exc)
        return None


def _monid_paid_budget_guard(provider: str, endpoint: str, est_cost: float) -> bool:
    if os.getenv("MONID_PAID_SOCIAL_FALLBACK", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    db_path = _resolve_budget_db_path()
    if db_path is None:
        return True
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
            ok, _reason = check_and_reserve_budget(
                conn,
                provider="monid",
                estimated_cost=float(est_cost),
            )
            return bool(ok)
    except Exception:
        return False


def _monid_paid_cost_callback(
    provider: str,
    endpoint: str,
    cost_usd: float,
    hit: bool,
    *,
    lead_key: str = "treg_social_leads",
) -> None:
    db_path = _resolve_budget_db_path()
    if db_path is None:
        return
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
            record_enrichment_spend(
                conn,
                provider="monid",
                endpoint=endpoint,
                lead_key=lead_key,
                cost_usd=float(cost_usd),
                hit=bool(hit),
            )
            conn.commit()
    except Exception as exc:
        logging.getLogger(__name__).warning("monid paid cost callback skipped: %s", exc)


def _call_with_supported_kwargs(fn, *args, **kwargs):
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(*args, **kwargs)
        filtered = {k: v for k, v in kwargs.items() if k in params}
        return fn(*args, **filtered)
    except (TypeError, ValueError):
        return fn(*args)


def _live_x_call(
    query: str,
    *,
    budget_guard_fn=None,
    cost_callback=None,
) -> tuple[int | None, dict | None]:
    if is_monid_free_enabled():
        eff_guard = _monid_paid_budget_guard if budget_guard_fn is None else budget_guard_fn
        eff_cost = _monid_paid_cost_callback if cost_callback is None else cost_callback
        st, free_payload = _call_with_supported_kwargs(
            search_x_free,
            query,
            limit=20,
            budget_guard_fn=eff_guard,
            cost_callback=eff_cost,
        )
        if st == 200 and isinstance(free_payload, dict):
            return 200, free_payload
    return call_status(
        "anyapi.x.search.posts",
        method="POST",
        data={"query": query, "limit": 20, "queryType": "Latest"},
        timeout=60,
    )


def _keep_post(post: dict, since: int | None, bans: list[str]) -> bool:
    text = _text_of(post).casefold()
    if any(ban in text for ban in bans):
        return False
    created = post.get("createdUtc")
    if since is not None and created not in (None, ""):
        try:
            if int(created) < since:
                return False
        except (TypeError, ValueError):
            pass
    return True


def filter_x_payload(payload: dict, query: str) -> dict:
    """Apply since: and minus-words in code after a bare-query retry."""
    since = _since_epoch(query)
    bans = _minus_terms(query)

    def walk(node):
        if isinstance(node, list):
            dicts = [item for item in node if isinstance(item, dict)]
            if dicts and any(_looks_like_post(item) for item in dicts[:8]):
                return [item for item in node if not isinstance(item, dict) or _keep_post(item, since, bans)]
            return [walk(item) for item in node]
        if isinstance(node, dict):
            return {key: walk(value) for key, value in node.items()}
        return node

    walked = walk(copy.deepcopy(payload))
    return walked if isinstance(walked, dict) else payload


def search_x(
    query: str,
    *,
    call_fn=None,
    budget_guard_fn=None,
    cost_callback=None,
) -> dict | None:
    """Search as written. On HTTP 400, buyer queries retry without operators.

    A comment query keeps from:. Stripping it would search the whole site and
    reply_post_urls could open someone else's thread. That account is skipped.
    """
    if call_fn is not None:
        caller = call_fn
    elif budget_guard_fn is not None or cost_callback is not None:
        caller = lambda q: _live_x_call(q, budget_guard_fn=budget_guard_fn, cost_callback=cost_callback)
    else:
        caller = _live_x_call
    status, payload = caller(query)
    if status == 400 and re.search(r"(?<!\w)from:", query, flags=re.I):
        print("social: x search 400; skip from: query", flush=True)
        return None
    if status == 400:
        print("social: x search 400; retry without operators", flush=True)
        status, payload = caller(strip_operators(query))
        if status == 400 or not isinstance(payload, dict):
            print("social: x search fallback failed", flush=True)
            return None
        return filter_x_payload(payload, query)
    if not isinstance(payload, dict) or (isinstance(status, int) and status >= 400):
        return None
    return payload


def search_comments(url: str, *, call_fn=None) -> dict | None:
    """Replies on one post. Body is only the catalog fields: url, limit."""
    if call_fn is None and is_monid_free_enabled():
        free_res = search_x_replies_free(url, limit=COMMENT_LIMIT)
        if _posts(free_res):
            return free_res
    data = {"url": url, "limit": COMMENT_LIMIT}
    caller = call_fn or call
    payload = caller(
        "anyapi.x.post.comments",
        method="POST",
        data=data,
        timeout=60,
    )
    return payload if isinstance(payload, dict) else None


def search_reddit(
    subreddit: str,
    query: str,
    *,
    budget_guard_fn=None,
    cost_callback=None,
) -> dict | None:
    if check_monid_ready():
        eff_guard = _monid_paid_budget_guard if budget_guard_fn is None else budget_guard_fn
        eff_cost = _monid_paid_cost_callback if cost_callback is None else cost_callback
        anyapi_res = _call_with_supported_kwargs(
            search_reddit_anyapi,
            subreddit,
            query,
            budget_guard_fn=eff_guard,
            cost_callback=eff_cost,
        )
        if isinstance(anyapi_res, dict):
            return anyapi_res
    return call(
        "scrapecreators.x.v1-reddit-subreddit-search",
        query={
            "subreddit": subreddit,
            "query": query,
            "sort": "top",
            "timeframe": "week",
        },
        timeout=60,
    )


def _host(url: str) -> str:
    raw = url if "://" in url else "https://" + url
    return (urlparse(raw).hostname or "").lower().removeprefix("www.")


def _site(url: str) -> str:
    host = _host(url)
    if not host or "." not in host:
        return ""
    if any(host == skip or host.endswith("." + skip) for skip in SKIP_HOSTS):
        return ""
    return url.rstrip(".,;:)")


def _x_handle(url: str) -> str:
    match = X_RE.search(url or "")
    if not match:
        return ""
    handle = match.group(1)
    if handle.casefold() in X_NOISE:
        return ""
    return handle


def _urls(*chunks: object) -> list[str]:
    found: list[str] = []
    for chunk in chunks:
        if not isinstance(chunk, str):
            continue
        for raw in URL_RE.findall(chunk):
            url = raw.rstrip(".,;:)")
            if url not in found:
                found.append(url)
    return found


def _posts(payload: dict | None) -> list[dict]:
    found: list[dict] = []

    def walk(node: object) -> None:
        if isinstance(node, list):
            dicts = [item for item in node if isinstance(item, dict)]
            if dicts and any(_looks_like_post(item) for item in dicts[:8]):
                found.extend(dicts)
                return
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)

    walk(payload or {})
    return found


def _looks_like_post(item: dict) -> bool:
    return any(key in item for key in (
        "text", "full_text", "selftext", "title", "body",
        "authorUsername", "author", "author_username",
    ))


def _clean_handle(value: object, *, kind: str) -> str:
    text = str(value or "").strip().lstrip("@")
    if not text or " " in text or text.startswith("http"):
        return ""
    if kind == "x":
        if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", text) or text.casefold() in X_NOISE:
            return ""
        return text
    if text.casefold() in REDDIT_NOISE or not re.fullmatch(r"[A-Za-z0-9_-]{3,30}", text):
        return ""
    return text


def _author_name(post: dict, handle: str) -> str:
    for key in ("authorName", "author_name"):
        text = str(post.get(key) or "").strip()
        if text and not text.startswith("http"):
            return text[:160]
    author = post.get("author")
    if isinstance(author, dict):
        text = str(author.get("displayName") or author.get("name") or "").strip()
        if text:
            return text[:160]
    return handle


def _author_bio(post: dict) -> str:
    for key in ("authorBio", "author_bio"):
        val = str(post.get(key) or "").strip()
        if val:
            return val
    author = post.get("author") or post.get("user") or {}
    if isinstance(author, dict):
        return str(author.get("description") or author.get("bio") or "").strip()
    return ""


def _text_of(post: dict) -> str:
    parts = []
    for key in ("title", "text", "full_text", "selftext", "body"):
        value = post.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    return " ".join(parts)


def _substance(text: str) -> str:
    return re.sub(r"\s+", " ", URL_RE.sub(" ", text)).strip()


def _project_name(site: str) -> str:
    host = _host(site)
    return host.split(".")[0][:160] if host else ""


def _row(*, source: str, author_key: str, name: str, text: str, source_url: str,
         x_url: str, site: str, group: str) -> dict:
    handle = author_key.split(":", 1)[-1]
    social = []
    if x_url:
        social.append({
            "platform": "x",
            "url": x_url,
            "handle": _x_handle(x_url) or handle,
        })
    bio = re.sub(r"\s+", " ", text).strip()[:1000]
    return {
        "id": hashlib.sha256(f"{source}:{author_key}".encode()).hexdigest()[:24],
        "name": (name or handle)[:160],
        "username": "",
        "bio": bio,
        "sample": bio[:280],
        "links": [item for item in (site, x_url) if item],
        "source": source,
        "source_url": source_url or x_url or site,
        "group": group,
        "contact_url": x_url or site or source_url,
        "project": _project_name(site),
        "project_url": site,
        "what_they_do": bio[:220],
        "icp_match": True,
        "lead_tier": "A" if _STRONG_DEMAND.search(text) else "B",
        "demand_signal": "ugc_creative_demand" if _STRONG_DEMAND.search(text) else "buyer_intent",
        "founder_x": x_url,
        "founder_twitter": x_url,
        "social_verified": social,
        "social_contacts": social,
        "telegram_candidates": [],
    }


def _take(candidates: list[tuple[str, dict | None]], *, seen: set[str], cap: int) -> tuple[list[dict], set[str]]:
    """Keep up to `cap` new leads. Remember rejects and the leads we kept.

    Authors past the cap stay unseen, so a later night can still pick them up
    when this query rotates back.
    """
    rows: list[dict] = []
    remember: set[str] = set()
    local: set[str] = set()
    for key, row in candidates:
        if key in seen or key in local:
            continue
        local.add(key)
        if row is None:
            remember.add(key)
            continue
        if len(rows) >= cap:
            continue
        rows.append(row)
        remember.add(key)
    return rows, remember


def _resolve_max_post_age_days(max_post_age_days: int | None = None) -> int:
    if max_post_age_days is not None:
        return int(max_post_age_days)
    raw = os.getenv("SOCIAL_MAX_POST_AGE_DAYS")
    if raw is not None and str(raw).strip():
        try:
            return int(str(raw).strip())
        except ValueError:
            pass
    return DEFAULT_MAX_POST_AGE_DAYS


def _is_post_stale(post: dict, *, max_age_days: int, ref_epoch: float) -> bool:
    if max_age_days <= 0:
        return False
    for key in ("createdUtc", "created_utc", "postedAt", "createdAt", "created_at", "timestamp"):
        if key not in post:
            continue
        ep = _parse_epoch_seconds(post.get(key))
        if ep is not None:
            return (ref_epoch - float(ep)) > (float(max_age_days) * 86400.0)
    return False


def _ref_epoch(now: datetime | None = None) -> float:
    if now is None:
        return datetime.now(timezone.utc).timestamp()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc).timestamp()
    return now.astimezone(timezone.utc).timestamp()


def x_candidates(
    payload: dict | None,
    max_post_age_days: int | None = None,
    *,
    now: datetime | None = None,
) -> list[tuple[str, dict | None]]:
    eff_max_age = _resolve_max_post_age_days(max_post_age_days)
    ref_ep = _ref_epoch(now)
    out: list[tuple[str, dict | None]] = []
    for post in _posts(payload):
        if post.get("isReply") is True:
            continue
        handle = _clean_handle(
            post.get("authorUsername") or post.get("author_username") or post.get("username"),
            kind="x",
        )
        if not handle:
            author = post.get("author") or post.get("user") or {}
            if isinstance(author, dict):
                handle = _clean_handle(
                    author.get("handle") or author.get("username") or author.get("screen_name"),
                    kind="x",
                )
            elif isinstance(author, str):
                handle = _clean_handle(author, kind="x")
        if not handle:
            continue
        text = _text_of(post)
        author_bio = _author_bio(post)
        urls = _urls(text, post.get("url"))
        site = next((_site(url) for url in urls if _site(url)), "")
        key = "x:" + handle.casefold()
        if _is_post_stale(post, max_age_days=eff_max_age, ref_epoch=ref_ep):
            out.append((key, None))
            continue
        if is_social_noise_post(text, author_bio):
            out.append((key, None))
            continue
        # Search posts only. A short post with no site is noise and stays seen.
        # Comment authors go through comment_candidates and are not burned here.
        if not site and len(_substance(text)) < 40:
            out.append((key, None))
            continue
        x_url = f"https://x.com/{handle}"
        status = str(post.get("url") or "")
        if "x.com/" not in status and "twitter.com/" not in status:
            status = x_url
        out.append((key, _row(
            source="treg_x", author_key=key, name=_author_name(post, handle),
            text=text, source_url=status, x_url=x_url, site=site, group="x",
        )))
    return out


def reddit_candidates(
    payload: dict | None,
    subreddit: str,
    max_post_age_days: int | None = None,
    *,
    now: datetime | None = None,
) -> list[tuple[str, dict | None]]:
    eff_max_age = _resolve_max_post_age_days(max_post_age_days)
    ref_ep = _ref_epoch(now)
    out: list[tuple[str, dict | None]] = []
    for post in _posts(payload):
        author = post.get("author")
        if isinstance(author, dict):
            author = author.get("handle") or author.get("name") or author.get("username")
        if not author:
            author = post.get("authorUsername") or post.get("author_username")
        handle = _clean_handle(author, kind="reddit")
        if not handle:
            continue
        text = _text_of(post)
        author_bio = _author_bio(post)
        urls = _urls(text, post.get("url"), post.get("permalink"))
        site = next((_site(url) for url in urls if _site(url)), "")
        x_url = ""
        for url in urls:
            x_handle = _x_handle(url)
            if x_handle:
                x_url = f"https://x.com/{x_handle}"
                break
        key = "reddit:" + handle.casefold()
        if _is_post_stale(post, max_age_days=eff_max_age, ref_epoch=ref_ep):
            out.append((key, None))
            continue
        if is_social_noise_post(text, author_bio):
            out.append((key, None))
            continue
        if not site and not x_url:
            out.append((key, None))
            continue
        permalink = str(post.get("permalink") or "")
        if permalink.startswith("/"):
            permalink = "https://www.reddit.com" + permalink
        elif not permalink.startswith("http"):
            raw_url = str(post.get("url") or "")
            permalink = raw_url if "reddit.com" in raw_url else ""
        out.append((key, _row(
            source="treg_reddit", author_key=key, name=handle, text=text,
            source_url=permalink, x_url=x_url, site=site, group=f"r/{subreddit}",
        )))
    return out


def collect(*, day: date, seen: dict[str, str], cap: int,
            x_payload: dict | None, reddit_payload: dict | None,
            subreddit: str, max_post_age_days: int | None = None) -> tuple[list[dict], dict[str, str]]:
    """Turn the two payloads into lead rows and an updated seen map.

    A missing payload remembers nobody from that source: the call failed, and
    the same posts should be eligible tomorrow.
    """
    current = fresh_seen(seen, day)
    stamp = day.isoformat()
    day_now = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc)
    rows: list[dict] = []
    if x_payload is not None:
        picked, remember = _take(
            x_candidates(x_payload, max_post_age_days=max_post_age_days, now=day_now),
            seen=set(current),
            cap=cap,
        )
        rows.extend(picked)
        for key in remember:
            current[key] = stamp
    if reddit_payload is not None:
        picked, remember = _take(
            reddit_candidates(reddit_payload, subreddit, max_post_age_days=max_post_age_days, now=day_now),
            seen=set(current),
            cap=cap,
        )
        rows.extend(picked)
        for key in remember:
            current[key] = stamp
    return rows, current


def _x_author(post: dict) -> str:
    handle = _clean_handle(
        post.get("authorHandle") or post.get("authorUsername")
        or post.get("author_username") or post.get("username"),
        kind="x",
    )
    if handle:
        return handle
    author = post.get("author") or post.get("user") or {}
    if isinstance(author, dict):
        return _clean_handle(
            author.get("handle") or author.get("username") or author.get("screen_name"),
            kind="x",
        )
    if isinstance(author, str):
        return _clean_handle(author, kind="x")
    return ""


def comment_candidates(payload: dict | None) -> list[tuple[str, dict | None]]:
    """Authors of comments. Not x_candidates: replies are the point here.

    The brand and the founder are skipped. Supply-side pitches are rejects.
    """
    out: list[tuple[str, dict | None]] = []
    for post in _posts(payload):
        handle = _x_author(post)
        if not handle or handle.casefold() in BRAND_HANDLES:
            continue
        text = _text_of(post)
        author_bio = _author_bio(post)
        key = "x:" + handle.casefold()
        urls = _urls(text)
        site = next((_site(url) for url in urls if _site(url)), "")
        if is_supply_side(text) or is_social_noise_post(text, author_bio):
            out.append((key, None))
            continue
        # The 40-character seen mark belongs to search posts (x_candidates).
        # A short Pamba comment has no site; forgetting the author would block
        # a later comment that is actually a buyer.
        if not site and len(_substance(text)) < 40:
            continue
        if not site and not _COMMENT_BUYER_SIGNAL.search(text) and not _STRONG_DEMAND.search(text):
            continue
        x_url = f"https://x.com/{handle}"
        status = str(post.get("url") or "")
        if "x.com/" not in status and "twitter.com/" not in status:
            status = x_url
        out.append((key, _row(
            source="treg_x", author_key=key, name=_author_name(post, handle),
            text=text, source_url=status, x_url=x_url, site=site, group="x_comment",
        )))
    return out


def reply_post_urls(payload: dict | None, *, limit: int = POSTS_PER_BRAND) -> list[str]:
    urls: list[str] = []
    for post in _posts(payload):
        if post.get("isReply") is True:
            continue
        try:
            raw_replies = post.get("replyCount")
            if raw_replies is None:
                raw_replies = post.get("reply_count")
            if raw_replies is None:
                raw_replies = post.get("comments")
            replies = int(raw_replies or 0)
        except (TypeError, ValueError):
            replies = 0
        if replies <= 0:
            continue
        url = str(post.get("url") or "")
        if not url.startswith("http") or "status" not in url:
            continue
        urls.append(url)
        if len(urls) >= limit:
            break
    return urls


def _comment_supply_keys(payload: dict | None) -> set[str]:
    keys: set[str] = set()
    for post in _posts(payload):
        handle = _x_author(post)
        if not handle or handle.casefold() in BRAND_HANDLES:
            continue
        if is_supply_side(_text_of(post)):
            keys.add("x:" + handle.casefold())
    return keys


def _env_cap(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def format_social_log(stats: dict) -> str:
    line = (
        f"social: posts={stats['posts']} filtered={stats['filtered']} "
        f"comments={stats['comments']} supply={stats['supply']} admitted={stats['admitted']}"
    )
    if stats.get("x_call_failed"):
        return line + " x_call_failed"
    if stats.get("errors"):
        return line + f" errors={stats['errors']}"
    return line


def discover(*, day: date, seen: dict[str, str], cap: int,
             search_x_fn=search_x, search_reddit_fn=search_reddit,
             search_comments_fn=search_comments, x_cap: int = X_QUERY_CAP,
             comment_cap: int = X_COMMENT_CAP,
             market_profile: str = "global",
             max_post_age_days: int | None = None,
             budget_guard_fn=None,
             cost_callback=None) -> tuple[list[dict], dict[str, str], dict]:
    """All buyer queries plus competitor comments. Reddit stays on its own rotation.

    `cap` is the Reddit cap (TREG_SOCIAL_CAP). X keywords and comments have
    their own caps and do not share a budget.
    """
    current = fresh_seen(seen, day)
    stamp = day.isoformat()
    day_now = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc)
    rows: list[dict] = []
    posts = 0
    filtered = 0
    comments = 0
    supply_keys: set[str] = set()
    x_ok = 0
    x_fail = 0
    errors = 0
    budget_sec = float(os.getenv("TREG_SOCIAL_BUDGET_SEC", "210"))
    deadline = time.monotonic() + budget_sec

    def _invoke_search_x(q: str) -> dict | None:
        if budget_guard_fn is not None or cost_callback is not None:
            return _call_with_supported_kwargs(
                search_x_fn,
                q,
                budget_guard_fn=budget_guard_fn,
                cost_callback=cost_callback,
            )
        return search_x_fn(q)

    def _invoke_search_reddit(sub: str, theme: str) -> dict | None:
        if budget_guard_fn is not None or cost_callback is not None:
            return _call_with_supported_kwargs(
                search_reddit_fn,
                sub,
                theme,
                budget_guard_fn=budget_guard_fn,
                cost_callback=cost_callback,
            )
        return search_reddit_fn(sub, theme)

    def _run_x_queries(queries: list[str] | tuple[str, ...]) -> list[dict | None]:
        if not queries:
            return []
        enforce_budget = budget_sec > 0
        if enforce_budget and time.monotonic() >= deadline:
            return [None] * len(queries)
        if len(queries) > 1 and (search_x_fn is search_x or enforce_budget):
            out_payloads: list[dict | None] = [None] * len(queries)
            pool = ThreadPoolExecutor(max_workers=5)
            try:
                batch_size = 5
                for start in range(0, len(queries), batch_size):
                    if enforce_budget and time.monotonic() >= deadline:
                        break
                    chunk = list(enumerate(queries[start : start + batch_size], start=start))
                    fut_map = {pool.submit(_invoke_search_x, q): idx for idx, q in chunk}
                    wait_timeout = (
                        max(0.01, deadline - time.monotonic())
                        if enforce_budget
                        else None
                    )
                    done_futs, not_done = wait(fut_map.keys(), timeout=wait_timeout)
                    for fut in done_futs:
                        idx = fut_map[fut]
                        try:
                            out_payloads[idx] = fut.result()
                        except Exception:
                            out_payloads[idx] = None
                    for fut in not_done:
                        fut.cancel()
                    if not_done:
                        break
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            return out_payloads
        res_payloads: list[dict | None] = []
        for q in queries:
            if enforce_budget and time.monotonic() >= deadline:
                res_payloads.append(None)
                continue
            try:
                res_payloads.append(_invoke_search_x(q))
            except Exception:
                res_payloads.append(None)
        return res_payloads

    x_cands: list[tuple[str, dict | None]] = []
    b_queries = buyer_queries(day, market_profile=market_profile)
    b_payloads = _run_x_queries(b_queries)
    for query, payload in zip(b_queries, b_payloads):
        if payload is None:
            x_fail += 1
            errors += 1
            continue
        x_ok += 1
        raw = _posts(payload)
        posts += len(raw)
        filtered += sum(1 for post in raw if post.get("isReply") is True)
        grow = any(core in query for core in _GROW_CORE)
        large = any(core in query for core in _LARGE_CORE)
        classic = any(core in query for core in _CLASSIC_CORE)
        for key, row in x_candidates(payload, max_post_age_days=max_post_age_days, now=day_now):
            if row is None:
                filtered += 1
                x_cands.append((key, None))
                continue
            if is_social_noise_post(str(row.get("sample") or row.get("bio") or ""), str(row.get("bio") or "")):
                filtered += 1
                x_cands.append((key, None))
                continue
            if is_supply_side(f"{row.get('name') or ''} {row.get('bio') or ''}"):
                supply_keys.add(key)
                x_cands.append((key, None))
                continue
            # Clipper leads stay even if the bio says truck. Only grow queries.
            if grow and off_niche(str(row.get("bio") or "")):
                filtered += 1
                x_cands.append((key, None))
                continue
            if grow:
                row["buyer_lane"] = "grow"
            elif large:
                row["buyer_lane"] = "large"
            elif classic:
                row["buyer_lane"] = "classic"
            x_cands.append((key, row))
    picked, remember = _take(x_cands, seen=set(current), cap=x_cap)
    rows.extend(picked)
    for key in remember:
        current[key] = stamp

    comment_cands: list[tuple[str, dict | None]] = []
    c_queries = comment_post_queries(day)
    if not (budget_sec > 0 and time.monotonic() >= deadline):
        c_payloads = _run_x_queries(c_queries)
        for query, payload in zip(c_queries, c_payloads):
            if budget_sec > 0 and time.monotonic() >= deadline:
                break
            if payload is None:
                x_fail += 1
                errors += 1
                continue
            x_ok += 1
            for url in reply_post_urls(payload):
                if budget_sec > 0 and time.monotonic() >= deadline:
                    break
                try:
                    thread = search_comments_fn(url)
                except Exception:
                    thread = None
                if thread is None:
                    errors += 1
                    continue
                comments += len(_posts(thread))
                supply_keys.update(_comment_supply_keys(thread))
                comment_cands.extend(comment_candidates(thread))
    picked, remember = _take(comment_cands, seen=set(current), cap=comment_cap)
    rows.extend(picked)
    for key in remember:
        current[key] = stamp

    base_idx = day.toordinal() % len(REDDIT_ROTATION)
    reddit_targets = [REDDIT_ROTATION[base_idx]]
    if x_fail and not x_ok:
        reddit_targets.extend(
            REDDIT_ROTATION[(base_idx + offset) % len(REDDIT_ROTATION)]
            for offset in (1, 2)
        )
    for subreddit, theme in reddit_targets:
        if budget_sec > 0 and time.monotonic() >= deadline:
            break
        reddit_payload = _invoke_search_reddit(subreddit, theme)
        if reddit_payload is None:
            errors += 1
        else:
            picked, remember = _take(
                reddit_candidates(reddit_payload, subreddit, max_post_age_days=max_post_age_days, now=day_now),
                seen=set(current),
                cap=cap,
            )
            rows.extend(picked)
            for key in remember:
                current[key] = stamp

    stats = {
        "posts": posts,
        "filtered": filtered,
        "comments": comments,
        "supply": len(supply_keys),
        "admitted": len(rows),
        "errors": errors,
    }
    if x_fail and not x_ok:
        stats["x_call_failed"] = True
    return rows, current, stats


def _load_seen(path: Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    authors = raw.get("authors") if isinstance(raw, dict) else None
    return authors if isinstance(authors, dict) else {}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--seen", required=True)
    parser.add_argument("--day", default="", help="YYYY-MM-DD, defaults to today")
    parser.add_argument("--market-profile", default="global", choices=["global", "gcc_december"])
    args = parser.parse_args()
    day = date.fromisoformat(args.day) if args.day else date.today()
    cap = max(0, int(os.getenv("TREG_SOCIAL_CAP", "20")))
    seen_path = Path(args.seen)
    before = _load_seen(seen_path)
    try:
        rows, updated, stats = discover(
            day=day, seen=before, cap=cap,
            x_cap=_env_cap("X_QUERY_CAP", X_QUERY_CAP),
            comment_cap=_env_cap("X_COMMENT_CAP", X_COMMENT_CAP),
            market_profile=args.market_profile,
        )
    except Exception as exc:
        print(f"social: posts=0 filtered=0 comments=0 supply=0 admitted=0 x_call_failed ({exc.__class__.__name__})", flush=True)
        rows, updated = [], before
    else:
        print(format_social_log(stats), flush=True)
    Path(args.output).write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    )
    if updated != before:
        seen_path.parent.mkdir(parents=True, exist_ok=True)
        seen_path.write_text(json.dumps({"authors": updated}, ensure_ascii=False))


if __name__ == "__main__":
    main()
