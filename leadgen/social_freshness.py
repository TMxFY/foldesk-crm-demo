#!/usr/bin/env python3
"""Social profile freshness gate (`<= 60` day recency check + 14-day persistent cache).

Verifies that X, Instagram, TikTok, YouTube, and Reddit targets have recent
activity before spending paid enrichment credits or handing leads to manual
outreach. Fail-open on transient errors/429 (`unknown`), hard-reject on
confirmed inactivity (`stale_post` > `max_age_days` or explicit empty `no_posts`).
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from leadgen.monid_free_social import (
        EP_REDDIT_USER,
        _parse_epoch_seconds,
        fetch_instagram_profile_free,
        fetch_instagram_reels_free,
        fetch_reddit_subreddit_posts_free,
        fetch_tiktok_videos_free,
        fetch_youtube_channel_videos_free,
        run_monid_free_status,
        search_reddit_anyapi,
        search_x_free,
    )
except ImportError:
    try:
        from monid_free_social import (
            EP_REDDIT_USER,
            _parse_epoch_seconds,
            fetch_instagram_profile_free,
            fetch_instagram_reels_free,
            fetch_reddit_subreddit_posts_free,
            fetch_tiktok_videos_free,
            fetch_youtube_channel_videos_free,
            run_monid_free_status,
            search_reddit_anyapi,
            search_x_free,
        )
    except ImportError:
        from scripts.monid_free_social import (
            EP_REDDIT_USER,
            _parse_epoch_seconds,
            fetch_instagram_profile_free,
            fetch_instagram_reels_free,
            fetch_reddit_subreddit_posts_free,
            fetch_tiktok_videos_free,
            fetch_youtube_channel_videos_free,
            run_monid_free_status,
            search_reddit_anyapi,
            search_x_free,
        )


DEFAULT_MAX_POST_AGE_DAYS = 60
DEFAULT_CACHE_TTL_DAYS = 14
DEFAULT_CACHE_PATH = Path(
    os.environ.get("SOCIAL_FRESHNESS_CACHE_PATH")
    or (ROOT / "data" / "leadgen_state" / "social_freshness_cache.json")
)

_CACHE_LOCK = threading.RLock()
_SUPPORTED_PLATFORMS = frozenset({"x", "instagram", "tiktok", "youtube", "reddit"})
_X_NOISE = frozenset({"home", "search", "explore", "i", "share", "intent", "hashtag", "compose", "login", "signup"})
_IG_NOISE = frozenset({"p", "reel", "reels", "explore", "stories", "accounts", "directory", "tv", "about"})

_TIMESTAMP_KEYS = (
    "createdUtc",
    "created_utc",
    "postedAt",
    "createdAt",
    "created_at",
    "timestamp",
    "taken_at",
    "taken_at_timestamp",
    "takenAt",
    "createTime",
    "create_time",
    "publishedAt",
    "publishedTime",
    "uploadDate",
)
_POST_LIST_KEYS = ("posts", "videos", "reels", "items", "tweets", "latestPosts")
_WRAPPER_KEYS = ("data", "output", "result", "node")


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _resolve_cache_path(cache_path: Path | str | None = None) -> Path:
    if cache_path is not None:
        return Path(cache_path)
    env_raw = (os.environ.get("SOCIAL_FRESHNESS_CACHE_PATH") or "").strip()
    if env_raw:
        return Path(os.path.expanduser(env_raw))
    return DEFAULT_CACHE_PATH


def _normalize_platform(platform: str) -> str:
    p = str(platform or "").strip().lower()
    aliases = {
        "twitter": "x",
        "x": "x",
        "ig": "instagram",
        "instagram": "instagram",
        "tt": "tiktok",
        "tiktok": "tiktok",
        "yt": "youtube",
        "youtube": "youtube",
        "reddit": "reddit",
    }
    return aliases.get(p, "")


def _normalize_target(platform: str, raw_target: str) -> str:
    text = str(raw_target or "").strip()
    if not text:
        return ""
    if "://" in text:
        try:
            parsed = urlparse(text)
            host = (parsed.hostname or "").lower().removeprefix("www.")
            parts = [p for p in (parsed.path or "").split("/") if p]
            if platform == "x" and host in {"x.com", "twitter.com", "mobile.twitter.com"} and parts:
                cand = parts[0].lstrip("@")
                if cand.lower() not in _X_NOISE and re.fullmatch(r"[A-Za-z0-9_]{1,32}", cand):
                    return cand
                return ""
            if platform == "instagram" and host in {"instagram.com", "instagr.am"} and parts:
                cand = parts[0].lstrip("@")
                if cand.lower() not in _IG_NOISE and re.fullmatch(r"[A-Za-z0-9._]{2,64}", cand):
                    return cand
                return ""
            if platform == "tiktok" and "tiktok.com" in host and parts:
                cand = parts[0].lstrip("@")
                return cand if cand else ""
            if platform == "youtube" and ("youtube.com" in host or host == "youtu.be"):
                return text
            if platform == "reddit" and "reddit.com" in host and parts:
                if parts[0].lower() == "r" and len(parts) >= 2:
                    return f"r/{parts[1]}"
                if parts[0].lower() in {"u", "user"} and len(parts) >= 2:
                    return parts[1]
                return "/".join(parts[:2])
        except ValueError:
            return ""
    if platform in {"x", "instagram", "tiktok"}:
        cand = text.lstrip("@").strip("/")
        if platform == "x" and (cand.lower() in _X_NOISE or not re.fullmatch(r"[A-Za-z0-9_]{1,32}", cand)):
            return ""
        if platform == "instagram" and (cand.lower() in _IG_NOISE or not re.fullmatch(r"[A-Za-z0-9._]{2,64}", cand)):
            return ""
        return cand
    if platform == "reddit":
        clean = text.strip("/")
        if clean.lower().startswith("u/"):
            return clean[2:].strip()
        if clean.lower().startswith("user/"):
            return clean[5:].strip()
        return clean
    return text


def _contains_post_list(node: Any) -> bool:
    if not isinstance(node, Mapping):
        return False
    for key in _POST_LIST_KEYS:
        if isinstance(node.get(key), list):
            return True
    for wrap_key in ("data", "output", "result"):
        child = node.get(wrap_key)
        if isinstance(child, list):
            return True
        if isinstance(child, Mapping) and _contains_post_list(child):
            return True
    return False


def extract_latest_post_epoch(payload: Any) -> int | None:
    """Recursively extract the newest post Unix epoch from social API responses."""
    epochs: list[int] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, Mapping):
            return

        for key in (*_POST_LIST_KEYS, "data", "output", "result", "node"):
            val = node.get(key)
            if isinstance(val, (list, Mapping)):
                _walk(val)

        # Only suppress timestamp lookup on outer container dicts that wrap a post list
        # (so profile creation dates are never mistaken for posts when posts=[]).
        if _contains_post_list(node):
            return

        for key in _TIMESTAMP_KEYS:
            if key in node:
                ep = _parse_epoch_seconds(node.get(key), allow_relative=(key == "publishedTime"))
                if ep is not None:
                    epochs.append(ep)
                    break

    _walk(payload)
    return max(epochs) if epochs else None


def _has_explicit_empty_posts(payload: Any) -> bool:
    if isinstance(payload, list):
        return len(payload) == 0
    if not isinstance(payload, Mapping):
        return False

    saw_empty = False
    saw_nonempty = False

    def _inspect(node: Any) -> None:
        nonlocal saw_empty, saw_nonempty
        if isinstance(node, list):
            if len(node) == 0:
                saw_empty = True
            else:
                saw_nonempty = True
            return
        if not isinstance(node, Mapping):
            return
        for key in _POST_LIST_KEYS:
            val = node.get(key)
            if isinstance(val, list):
                if len(val) == 0:
                    saw_empty = True
                else:
                    saw_nonempty = True
        for wrap_key in ("data", "output", "result"):
            child = node.get(wrap_key)
            if isinstance(child, (list, Mapping)):
                _inspect(child)

    _inspect(payload)
    return saw_empty and not saw_nonempty


def _load_cache_locked(path: Path, now_epoch: float) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    ttl_sec = DEFAULT_CACHE_TTL_DAYS * 86400.0
    fresh_entries: dict[str, Any] = {}
    for k, v in raw.items():
        if not isinstance(v, Mapping):
            continue
        if str(v.get("status") or "") == "unknown":
            continue
        try:
            checked_at = float(v.get("checked_at_epoch") or 0.0)
        except (TypeError, ValueError):
            continue
        if checked_at > 0 and (now_epoch - checked_at) <= ttl_sec:
            fresh_entries[str(k)] = dict(v)
    return fresh_entries


def _save_cache_locked(path: Path, cache: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(dict(cache), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _read_cached_entry(
    cache_path: Path,
    cache_key: str,
    *,
    max_age_days: int,
    now_epoch: float,
) -> dict[str, Any] | None:
    with _CACHE_LOCK:
        cache = _load_cache_locked(cache_path, now_epoch)
        entry = cache.get(cache_key)
    if not isinstance(entry, Mapping):
        return None
    status = str(entry.get("status") or "")
    if status == "unknown":
        return None
    if status == "no_posts":
        return {
            "ok": True,
            "platform": str(entry.get("platform") or ""),
            "target": str(entry.get("target") or ""),
            "fresh": False,
            "status": "no_posts",
            "last_post_age_days": None,
            "latest_post_epoch": None,
            "max_age_days": int(max_age_days),
            "cached": True,
        }
    latest_epoch = entry.get("latest_post_epoch")
    if latest_epoch is None:
        return None
    try:
        ep_int = int(latest_epoch)
    except (TypeError, ValueError):
        return None
    age_days = round(max(0.0, (now_epoch - float(ep_int)) / 86400.0), 2)
    is_fresh = True if max_age_days <= 0 else (age_days <= float(max_age_days))
    return {
        "ok": True,
        "platform": str(entry.get("platform") or ""),
        "target": str(entry.get("target") or ""),
        "fresh": is_fresh,
        "status": "fresh" if is_fresh else "stale_post",
        "last_post_age_days": age_days,
        "latest_post_epoch": ep_int,
        "max_age_days": int(max_age_days),
        "cached": True,
    }


def _write_cached_entry(cache_path: Path, cache_key: str, record: Mapping[str, Any], now_epoch: float) -> None:
    if str(record.get("status") or "") == "unknown":
        return
    with _CACHE_LOCK:
        cache = _load_cache_locked(cache_path, now_epoch)
        cache[cache_key] = dict(record)
        _save_cache_locked(cache_path, cache)


def _parse_ig_scalar_count(val: Any) -> int | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return max(0, int(val))
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _extract_ig_posts_count(profile: Any) -> int | None:
    if not isinstance(profile, Mapping):
        return None
    containers: list[Mapping[str, Any]] = [profile]
    for wk in ("output", "data", "user", "result"):
        nested = profile.get(wk)
        if isinstance(nested, Mapping):
            containers.append(nested)

    scalar_count: int | None = None
    non_empty_list_len: int | None = None
    saw_empty_posts_list = False

    for node in containers:
        if scalar_count is None:
            for key in ("postsCount", "posts_count", "media_count", "post_count", "mediaCount", "posts"):
                if key not in node:
                    continue
                val = node.get(key)
                if isinstance(val, list):
                    continue
                parsed = _parse_ig_scalar_count(val)
                if parsed is not None:
                    scalar_count = parsed
                    break
            if scalar_count is None:
                edge = node.get("edge_owner_to_timeline_media")
                if isinstance(edge, Mapping) and edge.get("count") is not None:
                    parsed_edge = _parse_ig_scalar_count(edge.get("count"))
                    if parsed_edge is not None:
                        scalar_count = parsed_edge

        raw_posts = node.get("posts")
        if isinstance(raw_posts, list):
            if len(raw_posts) > 0 and non_empty_list_len is None:
                non_empty_list_len = len(raw_posts)
            elif len(raw_posts) == 0:
                saw_empty_posts_list = True

    if non_empty_list_len is not None:
        if scalar_count is not None and scalar_count > 0:
            return scalar_count
        return non_empty_list_len
    if scalar_count is not None:
        return scalar_count
    if saw_empty_posts_list:
        return 0
    return None


def _live_fetch_social_posts(
    platform: str,
    target: str,
    *,
    allow_paid_fallback: bool = False,
    budget_guard_fn: Callable[..., Any] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
) -> Any:
    paid_kw: dict[str, Any] = {}
    if budget_guard_fn is not None:
        paid_kw["budget_guard_fn"] = budget_guard_fn
    if cost_callback is not None:
        paid_kw["cost_callback"] = cost_callback

    if platform == "x":
        st, payload = search_x_free(
            f"from:{target}",
            limit=5,
            lane="contact_waterfall",
            allow_paid_fallback=allow_paid_fallback,
            **paid_kw,
        )
        return payload if st == 200 else None
    if platform == "instagram":
        return fetch_instagram_reels_free(target, limit=3, lane="contact_waterfall")
    if platform == "tiktok":
        return fetch_tiktok_videos_free(
            target,
            limit=3,
            lane="contact_waterfall",
            allow_paid_fallback=allow_paid_fallback,
            **paid_kw,
        )
    if platform == "youtube":
        return fetch_youtube_channel_videos_free(target, limit=3, lane="contact_waterfall")
    if platform == "reddit":
        if target.lower().startswith("r/"):
            sub = target[2:].strip()
            res = fetch_reddit_subreddit_posts_free(sub, sort="new", limit=3, lane="contact_waterfall")
            if res is not None:
                return res
            if allow_paid_fallback:
                return search_reddit_anyapi(
                    sub,
                    "*",
                    sort="new",
                    timeframe="month",
                    allow_paid_fallback=True,
                    **paid_kw,
                )
            return None
        st, payload = run_monid_free_status(
            EP_REDDIT_USER,
            {"username": target, "limit": 3},
            lane="contact_waterfall",
        )
        return payload if st == 200 else None
    return None


def _call_profile_fetcher(
    profile_fetcher_fn: Callable[..., Any],
    platform: str,
    target: str,
) -> Any:
    try:
        sig = inspect.signature(profile_fetcher_fn)
        params = list(sig.parameters.values())
        pos_count = sum(
            1
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_var_pos or pos_count >= 2:
            return profile_fetcher_fn(platform, target)
    except (TypeError, ValueError):
        pass
    return profile_fetcher_fn(target)


def check_social_freshness(
    platform: str,
    target: str,
    *,
    max_age_days: int = DEFAULT_MAX_POST_AGE_DAYS,
    now: datetime | None = None,
    cache_path: Path | None = None,
    fetcher_fn: Callable[[str, str], Any] | None = None,
    profile_fetcher_fn: Callable[..., Any] | None = None,
    allow_paid_fallback: bool = False,
    budget_guard_fn: Callable[..., Any] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
) -> dict[str, Any]:
    """Check whether `target` on `platform` has posted within `max_age_days`.

    Returns dict with keys: `ok`, `platform`, `target`, `fresh`, `status`,
    `last_post_age_days`, `latest_post_epoch`, `max_age_days`, `cached`.
    """
    norm_platform = _normalize_platform(platform)
    clean_target = _normalize_target(norm_platform, target) if norm_platform else ""
    if not norm_platform or norm_platform not in _SUPPORTED_PLATFORMS or not clean_target:
        return {
            "ok": True,
            "platform": norm_platform or str(platform or "").strip().lower(),
            "target": str(target or "").strip(),
            "fresh": True,
            "status": "unknown",
            "last_post_age_days": None,
            "latest_post_epoch": None,
            "max_age_days": int(max_age_days),
            "cached": False,
        }

    if int(max_age_days) <= 0:
        return {
            "ok": True,
            "platform": norm_platform,
            "target": clean_target,
            "fresh": True,
            "status": "fresh",
            "last_post_age_days": None,
            "latest_post_epoch": None,
            "max_age_days": int(max_age_days),
            "cached": False,
        }

    now_dt = _utc_now(now)
    now_epoch = now_dt.timestamp()
    resolved_cache = _resolve_cache_path(cache_path)
    cache_key = f"{norm_platform}:{clean_target.casefold()}"

    cached = _read_cached_entry(
        resolved_cache,
        cache_key,
        max_age_days=int(max_age_days),
        now_epoch=now_epoch,
    )
    if cached is not None:
        return cached

    raw_payload: Any = None
    try:
        if fetcher_fn is not None:
            raw_payload = fetcher_fn(norm_platform, clean_target)
        else:
            raw_payload = _live_fetch_social_posts(
                norm_platform,
                clean_target,
                allow_paid_fallback=allow_paid_fallback,
                budget_guard_fn=budget_guard_fn,
                cost_callback=cost_callback,
            )
    except Exception:
        raw_payload = None

    # Allow tuple `(status, payload)` from custom fetchers like `search_x_free`
    if isinstance(raw_payload, tuple) and len(raw_payload) == 2:
        st_code, tuple_body = raw_payload
        raw_payload = tuple_body if st_code == 200 else None

    latest_epoch = extract_latest_post_epoch(raw_payload)
    if latest_epoch is not None:
        age_days = round(max(0.0, (now_epoch - float(latest_epoch)) / 86400.0), 2)
        is_fresh = age_days <= float(max_age_days)
        status = "fresh" if is_fresh else "stale_post"
        _write_cached_entry(
            resolved_cache,
            cache_key,
            {
                "platform": norm_platform,
                "target": clean_target,
                "status": status,
                "latest_post_epoch": latest_epoch,
                "checked_at_epoch": now_epoch,
            },
            now_epoch,
        )
        return {
            "ok": True,
            "platform": norm_platform,
            "target": clean_target,
            "fresh": is_fresh,
            "status": status,
            "last_post_age_days": age_days,
            "latest_post_epoch": latest_epoch,
            "max_age_days": int(max_age_days),
            "cached": False,
        }

    if _has_explicit_empty_posts(raw_payload):
        if norm_platform == "instagram":
            inline_posts = _extract_ig_posts_count(raw_payload)
            if inline_posts is not None and inline_posts > 0:
                return {
                    "ok": True,
                    "platform": norm_platform,
                    "target": clean_target,
                    "fresh": True,
                    "status": "unknown",
                    "last_post_age_days": None,
                    "latest_post_epoch": None,
                    "max_age_days": int(max_age_days),
                    "cached": False,
                }
            if profile_fetcher_fn is not None or fetcher_fn is None:
                ig_paid_kw: dict[str, Any] = {}
                if budget_guard_fn is not None:
                    ig_paid_kw["budget_guard_fn"] = budget_guard_fn
                if cost_callback is not None:
                    ig_paid_kw["cost_callback"] = cost_callback
                try:
                    ig_prof = (
                        _call_profile_fetcher(profile_fetcher_fn, norm_platform, clean_target)
                        if profile_fetcher_fn is not None
                        else fetch_instagram_profile_free(
                            clean_target,
                            lane="contact_waterfall",
                            allow_paid_fallback=allow_paid_fallback,
                            **ig_paid_kw,
                        )
                    )
                except Exception:
                    ig_prof = None
                prof_epoch = extract_latest_post_epoch(ig_prof)
                if prof_epoch is not None:
                    age_days = round(max(0.0, (now_epoch - float(prof_epoch)) / 86400.0), 2)
                    is_fresh = age_days <= float(max_age_days)
                    status = "fresh" if is_fresh else "stale_post"
                    _write_cached_entry(
                        resolved_cache,
                        cache_key,
                        {
                            "platform": norm_platform,
                            "target": clean_target,
                            "status": status,
                            "latest_post_epoch": prof_epoch,
                            "checked_at_epoch": now_epoch,
                        },
                        now_epoch,
                    )
                    return {
                        "ok": True,
                        "platform": norm_platform,
                        "target": clean_target,
                        "fresh": is_fresh,
                        "status": status,
                        "last_post_age_days": age_days,
                        "latest_post_epoch": prof_epoch,
                        "max_age_days": int(max_age_days),
                        "cached": False,
                    }
                prof_posts = _extract_ig_posts_count(ig_prof)
                if ig_prof is None or prof_posts is None or prof_posts > 0:
                    return {
                        "ok": True,
                        "platform": norm_platform,
                        "target": clean_target,
                        "fresh": True,
                        "status": "unknown",
                        "last_post_age_days": None,
                        "latest_post_epoch": None,
                        "max_age_days": int(max_age_days),
                        "cached": False,
                    }
        _write_cached_entry(
            resolved_cache,
            cache_key,
            {
                "platform": norm_platform,
                "target": clean_target,
                "status": "no_posts",
                "latest_post_epoch": None,
                "checked_at_epoch": now_epoch,
            },
            now_epoch,
        )
        return {
            "ok": True,
            "platform": norm_platform,
            "target": clean_target,
            "fresh": False,
            "status": "no_posts",
            "last_post_age_days": None,
            "latest_post_epoch": None,
            "max_age_days": int(max_age_days),
            "cached": False,
        }

    # Fail-open on transient 429 / timeout / missing timestamps; do NOT cache unknown
    return {
        "ok": True,
        "platform": norm_platform,
        "target": clean_target,
        "fresh": True,
        "status": "unknown",
        "last_post_age_days": None,
        "latest_post_epoch": None,
        "max_age_days": int(max_age_days),
        "cached": False,
    }


def _extract_row_social_target(row: Mapping[str, Any]) -> tuple[str, str]:
    channel = str(row.get("channel") or "").strip().lower()

    def _find_x() -> str:
        cands = [
            row.get("contact_url") if channel == "x" else "",
            row.get("x_url"),
            row.get("founder_x"),
            row.get("founder_twitter"),
            row.get("twitter_url"),
            row.get("x_handle"),
            row.get("twitter_handle"),
            row.get("contact_url"),
            row.get("manual_action_url"),
            row.get("url"),
        ]
        for lnk in row.get("links") or []:
            cands.append(lnk)
        for cand in cands:
            s = str(cand or "").strip()
            if not s:
                continue
            if "://" in s or "x.com" in s.lower() or "twitter.com" in s.lower():
                h = _normalize_target("x", s)
                if h:
                    return h
            elif cand in (row.get("x_handle"), row.get("twitter_handle")):
                h = _normalize_target("x", s)
                if h:
                    return h
        return ""

    def _find_ig() -> str:
        cands = [
            row.get("contact_url") if channel == "instagram" else "",
            row.get("ig_url"),
            row.get("instagram_url"),
            row.get("instagram_handle"),
            row.get("instagram"),
            row.get("contact_url"),
            row.get("manual_action_url"),
            row.get("url"),
        ]
        for lnk in row.get("links") or []:
            cands.append(lnk)
        for cand in cands:
            s = str(cand or "").strip()
            if not s:
                continue
            if "://" in s or "instagram.com" in s.lower() or "instagr.am" in s.lower():
                h = _normalize_target("instagram", s)
                if h:
                    return h
            elif cand in (row.get("instagram_handle"), row.get("instagram")):
                h = _normalize_target("instagram", s)
                if h:
                    return h
        return ""

    if channel == "instagram":
        ig = _find_ig()
        return ("instagram", ig) if ig else ("", "")
    if channel == "x":
        xh = _find_x()
        return ("x", xh) if xh else ("", "")

    xh = _find_x()
    if xh:
        return ("x", xh)
    ig = _find_ig()
    if ig:
        return ("instagram", ig)
    return ("", "")


def _is_wa_row(row: Mapping[str, Any]) -> bool:
    ch = str(row.get("channel") or "").strip()
    return ch.upper().startswith("WA") or ch.lower() == "whatsapp"


def filter_fresh_social_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    max_age_days: int = DEFAULT_MAX_POST_AGE_DAYS,
    max_workers: int = 4,
    fetcher_fn: Callable[[str, str], Any] | None = None,
    profile_fetcher_fn: Callable[..., Any] | None = None,
    cache_path: Path | None = None,
    now: datetime | None = None,
    allow_paid_fallback: bool = False,
    budget_guard_fn: Callable[..., Any] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Batch-verify social freshness on X/IG rows and drop `stale_post`/`no_posts`."""
    row_list = [dict(r) for r in rows]
    stats_counter: Counter[str] = Counter()
    stats_counter["total"] = len(row_list)

    if not row_list or int(max_age_days) <= 0:
        for r in row_list:
            r.setdefault("last_post_age_days", None)
            r.setdefault("freshness_status", "fresh" if int(max_age_days) <= 0 else "unknown")
        stats_counter["kept"] = len(row_list)
        return row_list, [], dict(stats_counter)

    row_targets: list[tuple[str, str]] = [
        ("", "") if _is_wa_row(r) else _extract_row_social_target(r)
        for r in row_list
    ]
    unique_targets: list[tuple[str, str]] = []
    seen_target_keys: set[tuple[str, str]] = set()
    for plat, handle in row_targets:
        if not plat or not handle:
            continue
        key = (plat, handle.casefold())
        if key not in seen_target_keys:
            seen_target_keys.add(key)
            unique_targets.append((plat, handle))

    results_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    def _run_one(target_pair: tuple[str, str]) -> tuple[tuple[str, str], dict[str, Any]]:
        plat, handle = target_pair
        res = check_social_freshness(
            plat,
            handle,
            max_age_days=max_age_days,
            now=now,
            cache_path=cache_path,
            fetcher_fn=fetcher_fn,
            profile_fetcher_fn=profile_fetcher_fn,
            allow_paid_fallback=allow_paid_fallback,
            budget_guard_fn=budget_guard_fn,
            cost_callback=cost_callback,
        )
        return (plat, handle.casefold()), res

    eff_workers = max(1, min(int(max_workers), len(unique_targets) or 1))
    if eff_workers == 1 or len(unique_targets) <= 1:
        for pair in unique_targets:
            k, res = _run_one(pair)
            results_by_key[k] = res
    else:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            for k, res in pool.map(_run_one, unique_targets):
                results_by_key[k] = res

    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for row, (plat, handle) in zip(row_list, row_targets):
        if not plat or not handle:
            row.setdefault("last_post_age_days", None)
            row.setdefault("freshness_status", "not_applicable")
            stats_counter["skipped_no_social_handle"] += 1
            stats_counter["kept"] += 1
            kept.append(row)
            continue

        verdict = results_by_key.get((plat, handle.casefold())) or {
            "fresh": True,
            "status": "unknown",
            "last_post_age_days": None,
        }
        status = str(verdict.get("status") or "unknown")
        row["last_post_age_days"] = verdict.get("last_post_age_days")
        row["freshness_status"] = status
        row["freshness_platform"] = plat

        is_wa_channel = str(row.get("channel") or "").strip().upper().startswith("WA")
        if not is_wa_channel and (status in {"stale_post", "no_posts"} or verdict.get("fresh") is False):
            stats_counter[status] += 1
            stats_counter["dropped"] += 1
            dropped.append(row)
        else:
            stats_counter[status] += 1
            stats_counter["kept"] += 1
            kept.append(row)

    summary = {
        "total": stats_counter["total"],
        "kept": stats_counter["kept"],
        "dropped": stats_counter["dropped"],
        "fresh": stats_counter["fresh"],
        "stale_post": stats_counter["stale_post"],
        "no_posts": stats_counter["no_posts"],
        "unknown": stats_counter["unknown"],
        "skipped_no_social_handle": stats_counter["skipped_no_social_handle"],
    }
    return kept, dropped, summary
