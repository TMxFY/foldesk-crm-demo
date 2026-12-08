#!/usr/bin/env python3
"""Monid Free Social API (`provider="sft"`, $0.00/call) client, quota tracker & CLI.

Covers Reddit, X (Twitter), Instagram, TikTok, YouTube, and LinkedIn via the
authenticated ``monid`` CLI without requiring a paid USD balance:
  - 50 free calls / hour
  - 200 free calls / day shared across the 6 social platforms (resets 00:00 UTC)
  - Empty results do not consume quota
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from leadgen.monid_client import check_monid_ready, monid_bin
except ImportError:
    try:
        from monid_client import check_monid_ready, monid_bin
    except ImportError:
        from scripts.monid_client import check_monid_ready, monid_bin


PROVIDER = "sft"
DEFAULT_HOURLY_LIMIT = 50
DEFAULT_DAILY_LIMIT = 200
DEFAULT_LANE_DAILY_CAPS: dict[str, int] = {
    "social_x_reddit": 50,
    "contact_waterfall": 60,
    "follower_graph": 50,
    "discovery_tt_yt": 40,
    "default": 40,
}
DEFAULT_WAIT_SEC = 55
DEFAULT_TIMEOUT_SEC = 65

EP_X_SEARCH = "/free/x/search"
EP_X_REPLIES = "/free/x/replies"
EP_X_PROFILE = "/free/x/profile"
EP_X_FOLLOWERS = "/free/x/followers"
EP_REDDIT_SEARCH = "/free/reddit/search"
EP_REDDIT_SUBREDDIT_POSTS = "/free/reddit/subreddit-posts"
EP_REDDIT_USER = "/free/reddit/user"
EP_IG_PROFILE = "/free/instagram/profile"
EP_IG_REELS = "/free/instagram/reels"
EP_TIKTOK_SEARCH = "/free/tiktok/search"
EP_TIKTOK_PROFILE = "/free/tiktok/profile"
EP_TIKTOK_VIDEOS = "/free/tiktok/videos"
EP_YOUTUBE_SEARCH = "/free/youtube/search"
EP_YOUTUBE_CHANNEL = "/free/youtube/channel"
EP_YOUTUBE_CHANNEL_VIDEOS = "/free/youtube/channel-videos"
EP_LINKEDIN_SEARCH = "/free/linkedin/search"

PAID_PROVIDER_ANYAPI = "anyapi"
PAID_PROVIDER_LITESCRAPE = "litescrape"
PAID_PROVIDER_APIFY = "apify"
EP_PAID_REDDIT_SEARCH = "/reddit.subreddit_search"
EP_PAID_X_SEARCH = "/twitter.search"
EP_PAID_YOUTUBE_SEARCH = "/youtube/search"
EP_PAID_TIKTOK_PROFILE_VIDEOS = "/tiktok/profile-videos"
EP_PAID_IG_PROFILE = "/apify/instagram-profile-scraper"

EST_COST_REDDIT_ANYAPI = 0.0003
EST_COST_X_SEARCH_ANYAPI = 0.00039
EST_COST_YOUTUBE_LITESCRAPE = 0.00015
EST_COST_TIKTOK_LITESCRAPE = 0.00015
EST_COST_IG_PROFILE_APIFY = 0.00081
DEFAULT_MAX_VIDEO_AGE_DAYS = 60

_COLLECTION_KEYS = (
    "posts",
    "videos",
    "reels",
    "tweets",
    "results",
    "aweme_list",
    "items",
    "followers",
    "replies",
    "people",
    "profiles",
    "users",
    "comments",
)

_DEFAULT_QUOTA_PATH = Path(__file__).resolve().parent.parent / "data" / "leadgen_state" / "monid_free_quota.json"
_QUOTA_CACHE_LOCK = threading.Lock()
_QUOTA_CACHE: dict[str, "MonidFreeQuota"] = {}


def is_monid_free_enabled(*, binary_fn: Callable[[], str | None] | None = None) -> bool:
    """Return True when free ``sft`` social calls are enabled and ``monid`` is ready.

    Independent of paid USD wallet balance so free endpoints keep running even
    when paid balance is $0 or daily USD caps are exhausted.
    """
    if os.getenv("MONID_FREE_SOCIAL", "1").strip().lower() in {"0", "false", "no"}:
        return False
    if os.getenv("MONID_ENRICH", "1").strip().lower() in {"0", "false", "no"}:
        return False
    return check_monid_ready(binary_fn=binary_fn)


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _default_quota_path() -> Path:
    env_raw = (os.environ.get("MONID_FREE_QUOTA_PATH") or "").strip()
    if env_raw:
        return Path(os.path.expanduser(env_raw))
    return _DEFAULT_QUOTA_PATH


class MonidFreeQuota:
    """Thread-safe persistent UTC hourly/daily/per-lane quota tracker for Monid ``sft``."""

    def __init__(
        self,
        state_path: str | Path | None = None,
        *,
        hourly_limit: int = DEFAULT_HOURLY_LIMIT,
        daily_limit: int = DEFAULT_DAILY_LIMIT,
        lane_caps: Mapping[str, int] | None = None,
    ) -> None:
        self.state_path = Path(state_path) if state_path is not None else _default_quota_path()
        self.hourly_limit = max(1, int(hourly_limit))
        self.daily_limit = max(1, int(daily_limit))
        caps = dict(DEFAULT_LANE_DAILY_CAPS)
        if lane_caps:
            for k, v in lane_caps.items():
                caps[str(k)] = max(0, int(v))
        self.lane_caps = caps
        self._lock = threading.RLock()

    def _fresh_state(self, now_dt: datetime) -> dict[str, Any]:
        return {
            "day_utc": now_dt.strftime("%Y-%m-%d"),
            "hour_utc": now_dt.strftime("%Y-%m-%dT%H"),
            "day_used": 0,
            "hour_used": 0,
            "empty_calls": 0,
            "lanes": {},
            "cooldown_until_epoch": 0.0,
        }

    def _roll_state(self, raw: Mapping[str, Any] | None, now_dt: datetime) -> dict[str, Any]:
        day_str = now_dt.strftime("%Y-%m-%d")
        hour_str = now_dt.strftime("%Y-%m-%dT%H")
        now_epoch = now_dt.timestamp()
        state = self._fresh_state(now_dt)
        if not isinstance(raw, Mapping):
            return state

        prev_day = str(raw.get("day_utc") or "")
        prev_hour = str(raw.get("hour_utc") or "")
        if prev_day != day_str:
            return state

        state["day_used"] = max(0, int(raw.get("day_used") or 0))
        state["empty_calls"] = max(0, int(raw.get("empty_calls") or 0))
        lanes_raw = raw.get("lanes")
        if isinstance(lanes_raw, Mapping):
            state["lanes"] = {str(k): max(0, int(v or 0)) for k, v in lanes_raw.items()}

        if prev_hour == hour_str:
            state["hour_used"] = max(0, int(raw.get("hour_used") or 0))
        else:
            state["hour_used"] = 0

        cooldown = float(raw.get("cooldown_until_epoch") or 0.0)
        state["cooldown_until_epoch"] = cooldown if cooldown > now_epoch else 0.0
        return state

    def _load(self, now_dt: datetime) -> dict[str, Any]:
        if not self.state_path.is_file():
            return self._fresh_state(now_dt)
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            raw = None
        return self._roll_state(raw, now_dt)

    def _save(self, state: Mapping[str, Any]) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(
                f".{self.state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            tmp.write_text(json.dumps(dict(state), ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _lane_cap(self, lane: str) -> int:
        clean = (lane or "default").strip() or "default"
        if clean in self.lane_caps:
            return self.lane_caps[clean]
        return self.lane_caps.get("default", DEFAULT_DAILY_LIMIT)

    def can_call(self, lane: str = "default", *, now: datetime | None = None) -> tuple[bool, str]:
        now_dt = _utc_now(now)
        clean_lane = (lane or "default").strip() or "default"
        with self._lock:
            state = self._load(now_dt)
            if float(state.get("cooldown_until_epoch") or 0.0) > now_dt.timestamp():
                return False, "cooldown"
            if int(state.get("hour_used") or 0) >= self.hourly_limit:
                return False, "hourly_limit"
            if int(state.get("day_used") or 0) >= self.daily_limit:
                return False, "daily_limit"
            lane_used = int((state.get("lanes") or {}).get(clean_lane, 0))
            if lane_used >= self._lane_cap(clean_lane):
                return False, f"lane_limit:{clean_lane}"
            return True, "ok"

    def record_call(
        self,
        lane: str = "default",
        *,
        empty: bool = False,
        rate_limited: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_dt = _utc_now(now)
        clean_lane = (lane or "default").strip() or "default"
        with self._lock:
            state = self._load(now_dt)
            if rate_limited:
                next_hour_dt = now_dt.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                cooldown_until = min(now_dt.timestamp() + 900.0, next_hour_dt.timestamp())
                state["cooldown_until_epoch"] = round(max(now_dt.timestamp() + 1.0, cooldown_until), 3)
            elif empty:
                state["empty_calls"] = int(state.get("empty_calls") or 0) + 1
            else:
                state["hour_used"] = int(state.get("hour_used") or 0) + 1
                state["day_used"] = int(state.get("day_used") or 0) + 1
                lanes = dict(state.get("lanes") or {})
                lanes[clean_lane] = int(lanes.get(clean_lane, 0)) + 1
                state["lanes"] = lanes
            self._save(state)
            return self.snapshot(now=now_dt)

    def snapshot(self, now: datetime | None = None) -> dict[str, Any]:
        now_dt = _utc_now(now)
        with self._lock:
            state = self._load(now_dt)
            hour_used = int(state.get("hour_used") or 0)
            day_used = int(state.get("day_used") or 0)
            cooldown = float(state.get("cooldown_until_epoch") or 0.0)
            lanes = dict(state.get("lanes") or {})
            lane_remaining = {
                k: max(0, cap - int(lanes.get(k, 0))) for k, cap in self.lane_caps.items()
            }
            return {
                "day_utc": state["day_utc"],
                "hour_utc": state["hour_utc"],
                "hour_used": hour_used,
                "hourly_limit": self.hourly_limit,
                "hour_remaining": max(0, self.hourly_limit - hour_used),
                "day_used": day_used,
                "daily_limit": self.daily_limit,
                "day_remaining": max(0, self.daily_limit - day_used),
                "empty_calls": int(state.get("empty_calls") or 0),
                "lanes": lanes,
                "lane_remaining": lane_remaining,
                "cooldown_active": cooldown > now_dt.timestamp(),
                "cooldown_until_epoch": cooldown,
                "state_path": str(self.state_path),
            }


def get_default_quota() -> MonidFreeQuota:
    path = _default_quota_path()
    key = str(path)
    with _QUOTA_CACHE_LOCK:
        q = _QUOTA_CACHE.get(key)
        if q is None:
            q = MonidFreeQuota(path)
            _QUOTA_CACHE[key] = q
        return q


def _extract_json_dict(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            return {"items": parsed}
        return None
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(raw[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None


def _looks_rate_limited(parsed: Mapping[str, Any] | None, stderr: str) -> bool:
    chunks = [stderr or ""]
    if isinstance(parsed, Mapping):
        for key in ("message", "error", "code"):
            val = parsed.get(key)
            if val:
                chunks.append(json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val))
        prov = parsed.get("providerResponse")
        if isinstance(prov, Mapping) and prov.get("error"):
            chunks.append(json.dumps(prov["error"], ensure_ascii=False))
    blob = " ".join(chunks).lower()
    return any(tok in blob for tok in ("429", "rate limit", "rate_limit", "too many requests", "quota exceeded"))


def _is_empty_sft_output(out_dict: Mapping[str, Any] | None) -> bool:
    if not isinstance(out_dict, Mapping) or not out_dict:
        return True
    present_lists = [out_dict[k] for k in _COLLECTION_KEYS if isinstance(out_dict.get(k), list)]
    if present_lists and all(len(lst) == 0 for lst in present_lists):
        return True
    return False


def run_monid_free_status(
    endpoint: str,
    body: dict[str, Any] | None = None,
    *,
    lane: str = "default",
    wait_sec: int = DEFAULT_WAIT_SEC,
    timeout: int = DEFAULT_TIMEOUT_SEC,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> tuple[int | None, dict[str, Any] | None]:
    """Execute ``monid run -p sft`` synchronously with quota tracking and status extraction."""
    if runner is None and binary_fn is None:
        if not is_monid_free_enabled():
            return None, None
    elif os.getenv("MONID_FREE_SOCIAL", "1").strip().lower() in {"0", "false", "no"}:
        return None, None
    elif os.getenv("MONID_ENRICH", "1").strip().lower() in {"0", "false", "no"}:
        return None, None

    active_quota = quota or get_default_quota()
    allowed, _reason = active_quota.can_call(lane)
    if not allowed:
        return 429, None

    if binary_fn is not None:
        binary = binary_fn()
        if not binary:
            return None, None
    elif runner is not None:
        binary = monid_bin() or "monid"
    else:
        binary = monid_bin()
        if not binary:
            return None, None

    cmd = [
        binary,
        "run",
        "-p",
        PROVIDER,
        "-e",
        endpoint,
        "-w",
        str(int(wait_sec)),
        "-j",
        "-i",
        json.dumps(body or {}, ensure_ascii=False),
    ]
    exec_fn = runner or subprocess.run
    try:
        proc = exec_fn(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 504, None
    except OSError:
        return None, None

    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    returncode = getattr(proc, "returncode", 1)
    parsed = _extract_json_dict(stdout)

    http_status: int | None = None
    if isinstance(parsed, Mapping):
        prov_resp = parsed.get("providerResponse")
        if isinstance(prov_resp, Mapping) and prov_resp.get("httpStatus") is not None:
            try:
                http_status = int(prov_resp["httpStatus"])
            except (TypeError, ValueError):
                http_status = None
        if http_status is None and parsed.get("httpStatus") is not None:
            try:
                http_status = int(parsed["httpStatus"])
            except (TypeError, ValueError):
                http_status = None
        if http_status is None and parsed.get("statusCode") is not None:
            try:
                http_status = int(parsed["statusCode"])
            except (TypeError, ValueError):
                http_status = None

    if http_status == 429 or _looks_rate_limited(parsed, stderr):
        active_quota.record_call(lane, rate_limited=True)
        return 429, None

    if http_status is not None and http_status >= 400:
        return http_status, None

    if isinstance(parsed, Mapping):
        status_val = str(parsed.get("status") or "").strip().upper()
        if status_val in {"FAILED", "ERROR", "CANCELLED"}:
            return 500, None

    if returncode != 0:
        return (http_status or 500), None
    if parsed is None:
        return None, None
    if isinstance(parsed, Mapping) and parsed.get("error") and not any(
        k in parsed for k in ("output", "result", "data", *_COLLECTION_KEYS)
    ):
        return (http_status or 500), None

    if "output" in parsed:
        raw_out = parsed.get("output")
    elif "result" in parsed and isinstance(parsed.get("result"), (dict, list)):
        raw_out = parsed["result"]
    elif "data" in parsed and isinstance(parsed.get("data"), (dict, list)):
        raw_out = parsed["data"]
    else:
        raw_out = parsed

    if raw_out is None:
        active_quota.record_call(lane, empty=True)
        return 200, {}

    if isinstance(raw_out, list):
        out_dict: dict[str, Any] = {"items": raw_out}
    elif isinstance(raw_out, dict):
        out_dict = dict(raw_out)
    else:
        out_dict = {"value": raw_out}

    is_empty = _is_empty_sft_output(out_dict)
    active_quota.record_call(lane, empty=is_empty)
    return 200, out_dict


def _clean_handle(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" in text:
        return text
    return text.lstrip("@")


def _clean_social_username(raw: str, *, platform: str = "") -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" in text:
        if platform == "tiktok":
            m = re.search(r"tiktok\.com/@([A-Za-z0-9._]{1,64})", text, re.I)
            if m:
                return m.group(1).strip(".")
        elif platform == "instagram":
            m = re.search(r"instagram\.com/([A-Za-z0-9._]{1,64})", text, re.I)
            if m:
                return m.group(1)
        elif platform == "x":
            m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,32})", text, re.I)
            if m:
                return m.group(1)
    return text.lstrip("@").strip("/")


_RELATIVE_AGE_RE = re.compile(
    r"\b(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago\b",
    re.I,
)
_RELATIVE_UNIT_SECONDS = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 7 * 86400,
    "month": 30 * 86400,
    "year": 365 * 86400,
}


def _parse_epoch_seconds(
    raw: Any,
    *,
    now: datetime | None = None,
    allow_relative: bool = False,
) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw):
            return None
        ts = float(raw)
        if ts > 1e11:
            ts /= 1000.0
        if 946_684_800.0 <= ts <= 4_102_444_800.0:
            return int(ts)
        return None
    text = str(raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        try:
            ts = float(text)
        except ValueError:
            return None
        if ts > 1e11:
            ts /= 1000.0
        if 946_684_800.0 <= ts <= 4_102_444_800.0:
            return int(ts)
        return None
    iso_text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    if iso_text.endswith(("Z", "z")):
        iso_text = iso_text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
    except (TypeError, ValueError):
        pass
    if allow_relative:
        m = _RELATIVE_AGE_RE.search(text)
        if m:
            qty = max(0, int(m.group(1)))
            unit = m.group(2).lower()
            delta = qty * _RELATIVE_UNIT_SECONDS.get(unit, 0)
            if delta >= 0:
                return int(_utc_now(now).timestamp()) - delta
    return None


def _parse_iso_epoch(raw: Any) -> int | None:
    return _parse_epoch_seconds(raw)


_ITEM_EPOCH_KEYS = (
    ("createdUtc", False),
    ("created_utc", False),
    ("postedAt", False),
    ("createdAt", False),
    ("created_at", False),
    ("taken_at", False),
    ("takenAt", False),
    ("createTime", False),
    ("create_time", False),
    ("publishedAt", False),
    ("uploadDate", False),
    ("publishedTime", True),
    ("publishedTimeText", True),
    ("timestamp", False),
)


def _extract_item_epoch(item: Mapping[str, Any], *, now: datetime | None = None) -> int | None:
    for key, allow_rel in _ITEM_EPOCH_KEYS:
        if key not in item:
            continue
        epoch = _parse_epoch_seconds(item.get(key), now=now, allow_relative=allow_rel)
        if epoch is not None:
            return epoch
    return None


def _normalize_sft_post(post: Mapping[str, Any], *, platform: str) -> dict[str, Any]:
    out = dict(post)
    author = out.get("author")
    handle = ""
    display_name = ""
    if isinstance(author, Mapping):
        handle = str(
            author.get("handle")
            or author.get("username")
            or author.get("userName")
            or author.get("screen_name")
            or author.get("uniqueId")
            or author.get("channelHandle")
            or ""
        ).strip().lstrip("@")
        display_name = str(
            author.get("displayName") or author.get("name") or author.get("nickname") or ""
        ).strip()
        if handle or display_name:
            author_copy = dict(author)
            if handle:
                author_copy.setdefault("username", handle)
                author_copy.setdefault("screen_name", handle)
            if display_name or handle:
                author_copy.setdefault("name", display_name or handle)
            out["author"] = author_copy
    elif isinstance(author, str):
        handle = author.strip().lstrip("@")

    if not handle:
        handle = str(
            out.get("authorUsername")
            or out.get("author_username")
            or out.get("userName")
            or out.get("username")
            or out.get("channelHandle")
            or ""
        ).strip().lstrip("@")
    if not display_name:
        display_name = str(
            out.get("authorName") or out.get("author_name") or out.get("channelName") or ""
        ).strip()

    if handle:
        out.setdefault("authorUsername", handle)
        if platform == "reddit" and not out.get("author"):
            out["author"] = handle
    if display_name or handle:
        out.setdefault("authorName", display_name or handle)

    if not out.get("text") and isinstance(out.get("fullText"), str):
        out["text"] = out["fullText"]

    epoch = _extract_item_epoch(out)
    if epoch is not None:
        out["createdUtc"] = epoch
        if not out.get("postedAt"):
            out["postedAt"] = datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    if out.get("replyCount") is None and out.get("comments") is not None:
        try:
            out["replyCount"] = int(out["comments"])
        except (TypeError, ValueError):
            pass

    if platform == "reddit":
        if out.get("selftext") is None:
            fallback_txt = out.get("body") if isinstance(out.get("body"), str) else out.get("text")
            if isinstance(fallback_txt, str):
                out["selftext"] = fallback_txt
        raw_perm = str(out.get("permalink") or "").strip()
        if raw_perm.startswith("/"):
            out["permalink"] = "https://www.reddit.com" + raw_perm
        elif not raw_perm:
            raw_url = str(out.get("url") or "").strip()
            if "reddit.com" in raw_url:
                out["permalink"] = raw_url
    elif platform == "youtube":
        if not out.get("url") and out.get("videoId"):
            out["url"] = f"https://www.youtube.com/watch?v={out['videoId']}"

    return out


def _normalize_post_list_payload(
    payload: dict[str, Any] | None,
    *,
    platform: str,
    list_keys: tuple[str, ...] = ("posts", "replies", "videos", "reels", "tweets", "items"),
) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or not payload:
        return None
    out = dict(payload)
    norm_rows: list[dict[str, Any]] = []
    matched_key = ""
    container: Mapping[str, Any] = out
    for key in list_keys:
        raw_list = container.get(key)
        if isinstance(raw_list, list):
            matched_key = key
            norm_rows = [_normalize_sft_post(item, platform=platform) for item in raw_list if isinstance(item, Mapping)]
            break
    if not matched_key:
        for wrap_key in ("data", "result", "output"):
            nested = out.get(wrap_key)
            if isinstance(nested, Mapping):
                for key in list_keys:
                    raw_list = nested.get(key)
                    if isinstance(raw_list, list):
                        matched_key = key
                        norm_rows = [
                            _normalize_sft_post(item, platform=platform)
                            for item in raw_list
                            if isinstance(item, Mapping)
                        ]
                        break
            if matched_key:
                break
    if not matched_key:
        return out
    out[matched_key] = norm_rows
    if matched_key == "replies" or (platform in {"x", "reddit"} and matched_key != "posts"):
        out.setdefault("posts", norm_rows)
    elif platform == "instagram" and matched_key != "reels":
        out.setdefault("reels", norm_rows)
        out.setdefault("posts", norm_rows)
    elif platform == "instagram" and matched_key == "reels":
        out.setdefault("posts", norm_rows)
    elif platform in {"tiktok", "youtube"} and matched_key != "videos":
        out.setdefault("videos", norm_rows)
    return out


def filter_videos_by_age(
    items: Sequence[Mapping[str, Any]] | None,
    *,
    max_age_days: int = DEFAULT_MAX_VIDEO_AGE_DAYS,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Drop videos older than `max_age_days` when a timestamp is present; keep if missing or `max_age_days <= 0`."""
    if not items:
        return []
    days = int(max_age_days)
    if days <= 0:
        return [dict(it) for it in items if isinstance(it, Mapping)]
    cutoff_epoch = _utc_now(now).timestamp() - (days * 86400.0)
    kept: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        epoch = _extract_item_epoch(item, now=now)
        if epoch is not None and float(epoch) < cutoff_epoch:
            continue
        kept.append(dict(item))
    return kept


def _check_paid_budget_guard(
    budget_guard_fn: Callable[..., Any] | None,
    provider: str,
    endpoint: str,
    estimated_cost: float,
) -> bool:
    if budget_guard_fn is None:
        return True
    try:
        sig = inspect.signature(budget_guard_fn)
        params = list(sig.parameters.values())
        pos_count = sum(
            1
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_var_pos or pos_count >= 3:
            res = budget_guard_fn(provider, endpoint, float(estimated_cost))
        elif pos_count == 2:
            res = budget_guard_fn(provider, float(estimated_cost))
        elif any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
            res = budget_guard_fn(
                provider=provider,
                endpoint=endpoint,
                estimated_cost=float(estimated_cost),
            )
        else:
            kw: dict[str, Any] = {}
            pnames = {p.name for p in params}
            if "provider" in pnames:
                kw["provider"] = provider
            if "endpoint" in pnames:
                kw["endpoint"] = endpoint
            if "estimated_cost" in pnames:
                kw["estimated_cost"] = float(estimated_cost)
            res = budget_guard_fn(**kw)
    except Exception:
        return False
    if isinstance(res, tuple):
        return bool(res[0]) if res else False
    return bool(res)


def _emit_paid_cost(
    cost_callback: Callable[[str, str, float, bool], None] | None,
    provider: str,
    endpoint: str,
    estimated_cost: float,
    hit: bool,
) -> None:
    if cost_callback is None:
        return
    try:
        cost_callback(provider, endpoint, float(estimated_cost), bool(hit))
    except Exception as exc:
        logging.getLogger(__name__).warning("monid_free_social cost_callback failed: %s", exc)


def _is_paid_social_fallback_allowed(
    *,
    allow_paid_fallback: bool | None,
    runner: Callable[..., Any] | None,
    budget_guard_fn: Callable[..., Any] | None,
    provider: str,
    endpoint: str,
    estimated_cost: float,
) -> bool:
    eff_allow = (runner is None) if allow_paid_fallback is None else bool(allow_paid_fallback)
    if not eff_allow:
        return False
    if os.getenv("MONID_PAID_SOCIAL_FALLBACK", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    if os.getenv("MONID_ENRICH", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    return _check_paid_budget_guard(budget_guard_fn, provider, endpoint, estimated_cost)


def _run_monid_cli(
    provider: str,
    endpoint: str,
    *,
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    wait_sec: int = 35,
    timeout: int = 45,
    binary_fn: Callable[[], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    if os.getenv("MONID_ENRICH", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    if runner is not None:
        try:
            sig = inspect.signature(runner)
            pnames = set(sig.parameters.keys())
            if {"provider", "endpoint"} <= pnames:
                direct = runner(provider, endpoint, query=query, body=body)
                if isinstance(direct, list):
                    return {"items": direct}
                return dict(direct) if isinstance(direct, Mapping) else None
        except (TypeError, ValueError):
            pass

    if runner is None and binary_fn is None:
        if not check_monid_ready():
            return None

    if binary_fn is not None:
        binary = binary_fn()
        if not binary:
            return None
    elif runner is not None:
        binary = monid_bin() or "monid"
    else:
        binary = monid_bin()
        if not binary:
            return None

    cmd = [
        binary,
        "run",
        "-p",
        provider,
        "-e",
        endpoint,
        "-w",
        str(int(wait_sec)),
        "-j",
    ]
    if query is not None:
        cmd.extend(["--query", json.dumps(query, ensure_ascii=False)])
    if body is not None:
        cmd.extend(["-i", json.dumps(body, ensure_ascii=False)])

    exec_fn = runner or subprocess.run
    try:
        proc = exec_fn(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None

    stdout = getattr(proc, "stdout", "") or ""
    returncode = getattr(proc, "returncode", 1)
    parsed = _extract_json_dict(stdout)
    if parsed is None:
        return None

    http_status: int | None = None
    prov_resp = parsed.get("providerResponse")
    if isinstance(prov_resp, Mapping) and prov_resp.get("httpStatus") is not None:
        try:
            http_status = int(prov_resp["httpStatus"])
        except (TypeError, ValueError):
            http_status = None
    if http_status is None and parsed.get("httpStatus") is not None:
        try:
            http_status = int(parsed["httpStatus"])
        except (TypeError, ValueError):
            http_status = None
    if http_status is None and parsed.get("statusCode") is not None:
        try:
            http_status = int(parsed["statusCode"])
        except (TypeError, ValueError):
            http_status = None

    if http_status is not None and http_status >= 400:
        return None
    status_val = str(parsed.get("status") or "").strip().upper()
    if status_val in {"FAILED", "ERROR", "CANCELLED"}:
        return None
    if returncode != 0:
        return None
    if isinstance(parsed, Mapping) and parsed.get("error") and not any(
        k in parsed for k in ("output", "result", "data", *_COLLECTION_KEYS)
    ):
        return None

    if "output" in parsed:
        raw_out = parsed.get("output")
    elif "result" in parsed and isinstance(parsed.get("result"), (dict, list)):
        raw_out = parsed["result"]
    elif "data" in parsed and isinstance(parsed.get("data"), (dict, list)):
        raw_out = parsed["data"]
    else:
        raw_out = parsed

    if raw_out is None:
        return None
    if isinstance(raw_out, list):
        return {"items": raw_out}
    if isinstance(raw_out, dict):
        return dict(raw_out)
    return {"value": raw_out}


def search_x_free(
    query: str,
    *,
    limit: int = 20,
    lane: str = "social_x_reddit",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
    allow_paid_fallback: bool | None = None,
    budget_guard_fn: Callable[[str, str, float], bool] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
    paid_runner: Callable[..., Any] | None = None,
) -> tuple[int | None, dict[str, Any] | None]:
    q = " ".join(str(query or "").split())[:300].strip()
    if not q:
        return 400, None
    lim = max(1, min(20, int(limit)))
    st, payload = run_monid_free_status(
        EP_X_SEARCH,
        {"query": q, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st == 429 and _is_paid_social_fallback_allowed(
        allow_paid_fallback=allow_paid_fallback,
        runner=runner,
        budget_guard_fn=budget_guard_fn,
        provider=PAID_PROVIDER_ANYAPI,
        endpoint=EP_PAID_X_SEARCH,
        estimated_cost=EST_COST_X_SEARCH_ANYAPI,
    ):
        paid_out = _run_monid_cli(
            PAID_PROVIDER_ANYAPI,
            EP_PAID_X_SEARCH,
            body={"query": q, "queryType": "Latest"},
            wait_sec=35,
            timeout=45,
            binary_fn=binary_fn,
            runner=paid_runner,
        )
        if paid_out is not None:
            norm_paid = (
                _normalize_post_list_payload(
                    paid_out,
                    platform="x",
                    list_keys=("posts", "tweets", "items", "results", "data"),
                )
                if paid_out
                else None
            )
            _emit_paid_cost(
                cost_callback,
                PAID_PROVIDER_ANYAPI,
                EP_PAID_X_SEARCH,
                EST_COST_X_SEARCH_ANYAPI,
                bool(norm_paid and norm_paid.get("posts")),
            )
            if norm_paid:
                return 200, norm_paid
    if st != 200 or not payload:
        return st, None
    return 200, _normalize_post_list_payload(payload, platform="x", list_keys=("posts", "items"))


def search_reddit_anyapi(
    subreddit: str,
    query: str,
    *,
    sort: str = "top",
    timeframe: str = "week",
    runner: Callable[..., Any] | None = None,
    binary_fn: Callable[[], str | None] | None = None,
    allow_paid_fallback: bool = True,
    budget_guard_fn: Callable[[str, str, float], bool] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
) -> dict[str, Any] | None:
    """Search a subreddit via paid Monid `anyapi /reddit.subreddit_search` ($0.0003/call)."""
    if not allow_paid_fallback:
        return None
    if os.getenv("MONID_PAID_SOCIAL_FALLBACK", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    if not _check_paid_budget_guard(
        budget_guard_fn,
        PAID_PROVIDER_ANYAPI,
        EP_PAID_REDDIT_SEARCH,
        EST_COST_REDDIT_ANYAPI,
    ):
        return None
    sub = str(subreddit or "").strip().removeprefix("r/").strip()[:120]
    q_text = " ".join(str(query or "").split())[:300].strip()
    if not sub or not q_text:
        return None
    clean_sort = sort if sort in {"hot", "new", "top", "relevance", "comments"} else "top"
    clean_tf = timeframe if timeframe in {"hour", "day", "week", "month", "year", "all"} else "week"
    payload = _run_monid_cli(
        PAID_PROVIDER_ANYAPI,
        EP_PAID_REDDIT_SEARCH,
        body={"subreddit": sub, "query": q_text, "sort": clean_sort, "timeframe": clean_tf},
        wait_sec=35,
        timeout=45,
        binary_fn=binary_fn,
        runner=runner,
    )
    if payload is None:
        return None
    norm = _normalize_post_list_payload(
        payload,
        platform="reddit",
        list_keys=("posts", "items", "results", "data"),
    )
    _emit_paid_cost(
        cost_callback,
        PAID_PROVIDER_ANYAPI,
        EP_PAID_REDDIT_SEARCH,
        EST_COST_REDDIT_ANYAPI,
        bool(norm and norm.get("posts")),
    )
    return norm


def search_x_replies_free(
    post_url: str,
    *,
    limit: int = 20,
    lane: str = "social_x_reddit",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    target = str(post_url or "").strip()[:500]
    if len(target) < 5:
        return None
    lim = max(1, min(50, int(limit)))
    st, payload = run_monid_free_status(
        EP_X_REPLIES,
        {"post": target, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    return _normalize_post_list_payload(payload, platform="x", list_keys=("replies", "posts", "items"))


def search_reddit_free(
    subreddit: str,
    query: str,
    *,
    limit: int = 10,
    lane: str = "social_x_reddit",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    sub = str(subreddit or "").strip().removeprefix("r/").strip()
    q_text = " ".join(str(query or "").split()).strip()
    full_q = (f"subreddit:{sub} {q_text}" if sub else q_text).strip()[:300]
    if not full_q:
        return None
    lim = max(1, min(10, int(limit)))
    st, payload = run_monid_free_status(
        EP_REDDIT_SEARCH,
        {"query": full_q, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    return _normalize_post_list_payload(payload, platform="reddit", list_keys=("posts", "items"))


def fetch_reddit_subreddit_posts_free(
    subreddit: str,
    *,
    sort: str = "top",
    limit: int = 25,
    lane: str = "social_x_reddit",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    sub = str(subreddit or "").strip()[:200]
    if len(sub) < 2:
        return None
    clean_sort = sort if sort in {"hot", "new", "top"} else "top"
    lim = max(1, min(25, int(limit)))
    st, payload = run_monid_free_status(
        EP_REDDIT_SUBREDDIT_POSTS,
        {"subreddit": sub, "sort": clean_sort, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    return _normalize_post_list_payload(payload, platform="reddit", list_keys=("posts", "items"))


def _normalize_profile(payload: dict[str, Any] | None, *, platform: str) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or not payload:
        return None
    out = dict(payload)
    handle = str(out.get("handle") or out.get("username") or out.get("screen_name") or "").strip().lstrip("@")
    display_name = str(out.get("displayName") or out.get("full_name") or out.get("name") or handle).strip()
    bio = str(out.get("bio") or out.get("biography") or out.get("description") or "").strip()
    ext_url = str(out.get("externalUrl") or out.get("external_url") or out.get("website") or "").strip()
    avatar = str(out.get("avatarUrl") or out.get("profile_pic_url") or out.get("profile_image") or "").strip()
    try:
        followers = int(out.get("followers") or out.get("follower_count") or out.get("followers_count") or 0)
    except (TypeError, ValueError):
        followers = 0

    if handle:
        out.setdefault("handle", handle)
        out.setdefault("username", handle)
    if display_name:
        out.setdefault("displayName", display_name)
    if bio:
        out.setdefault("bio", bio)
    if avatar:
        out.setdefault("avatarUrl", avatar)
        out.setdefault("profile_image", avatar)

    if platform == "instagram":
        if display_name:
            out.setdefault("full_name", display_name)
        if bio:
            out.setdefault("biography", bio)
        if ext_url:
            out.setdefault("externalUrl", ext_url)
            out.setdefault("external_url", ext_url)
        out.setdefault("follower_count", followers)
        out.setdefault("followers", followers)
        if "verified" in out:
            out.setdefault("is_verified", bool(out.get("verified")))
        if "private" in out:
            out.setdefault("is_private", bool(out.get("private")))
        if avatar:
            out.setdefault("profile_pic_url", avatar)
    elif platform == "x":
        if handle:
            out.setdefault("screen_name", handle)
        if display_name:
            out.setdefault("name", display_name)
        if bio:
            out.setdefault("description", bio)
        out.setdefault("followers_count", followers)
        out.setdefault("followers", followers)
        if ext_url:
            out.setdefault("website", ext_url)
    return out


def _normalize_apify_ig_profile(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    node: Mapping[str, Any] | None = None
    items = payload.get("items")
    if isinstance(items, list) and items and isinstance(items[0], Mapping):
        node = items[0]
    elif isinstance(payload, Mapping) and payload:
        node = payload
    if not node:
        return None
    mapped = dict(node)
    if not mapped.get("displayName") and mapped.get("fullName"):
        mapped["displayName"] = mapped["fullName"]
    if not mapped.get("followers") and mapped.get("followersCount") is not None:
        mapped["followers"] = mapped["followersCount"]
    if not mapped.get("externalUrl"):
        ext_urls = mapped.get("externalUrls")
        if isinstance(ext_urls, list) and ext_urls:
            first_ext = ext_urls[0]
            if isinstance(first_ext, Mapping) and first_ext.get("url"):
                mapped["externalUrl"] = first_ext["url"]
            elif isinstance(first_ext, str) and first_ext.strip():
                mapped["externalUrl"] = first_ext.strip()
    if not mapped.get("avatarUrl") and (mapped.get("profilePicUrlHD") or mapped.get("profilePicUrl")):
        mapped["avatarUrl"] = mapped.get("profilePicUrlHD") or mapped.get("profilePicUrl")
    if isinstance(mapped.get("latestPosts"), list) and "posts" not in mapped:
        mapped["posts"] = [
            _normalize_sft_post(p, platform="instagram")
            for p in mapped["latestPosts"]
            if isinstance(p, Mapping)
        ]
    return _normalize_profile(mapped, platform="instagram")


def _normalize_tiktok_profile_from_videos(payload: Mapping[str, Any], *, handle: str) -> dict[str, Any] | None:
    node: Mapping[str, Any] | None = None
    for key in ("user", "author", "authorInfo", "userInfo", "profile"):
        cand = payload.get(key)
        if isinstance(cand, Mapping) and cand:
            node = cand
            break
    if node is None:
        for list_k in ("videos", "aweme_list", "items", "posts", "data"):
            lst = payload.get(list_k)
            if isinstance(lst, list) and lst and isinstance(lst[0], Mapping):
                auth = lst[0].get("author")
                if isinstance(auth, Mapping) and auth:
                    node = auth
                    break
    if node is None:
        if any(k in payload for k in ("handle", "username", "uniqueId", "bio", "signature", "followers", "followerCount")):
            node = payload
    if node is None:
        return None
    mapped = dict(node)
    if not mapped.get("handle") and (mapped.get("uniqueId") or mapped.get("unique_id")):
        mapped["handle"] = mapped.get("uniqueId") or mapped.get("unique_id")
    mapped.setdefault("handle", handle)
    if not mapped.get("displayName") and mapped.get("nickname"):
        mapped["displayName"] = mapped["nickname"]
    if not mapped.get("bio") and mapped.get("signature"):
        mapped["bio"] = mapped["signature"]
    if mapped.get("followers") is None and mapped.get("followerCount") is not None:
        mapped["followers"] = mapped["followerCount"]
    if not mapped.get("externalUrl"):
        bio_link = mapped.get("bioLink")
        if isinstance(bio_link, Mapping) and bio_link.get("link"):
            mapped["externalUrl"] = bio_link["link"]
    return _normalize_profile(mapped, platform="tiktok")


def fetch_instagram_profile_free(
    handle: str,
    *,
    lane: str = "contact_waterfall",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
    allow_paid_fallback: bool | None = None,
    budget_guard_fn: Callable[[str, str, float], bool] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
    paid_runner: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    target = _clean_handle(handle)[:200]
    if not target:
        return None
    clean_target = _clean_social_username(target, platform="instagram") or target
    st, payload = run_monid_free_status(
        EP_IG_PROFILE,
        {"handle": target},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st == 429 and _is_paid_social_fallback_allowed(
        allow_paid_fallback=allow_paid_fallback,
        runner=runner,
        budget_guard_fn=budget_guard_fn,
        provider=PAID_PROVIDER_APIFY,
        endpoint=EP_PAID_IG_PROFILE,
        estimated_cost=EST_COST_IG_PROFILE_APIFY,
    ):
        paid_out = _run_monid_cli(
            PAID_PROVIDER_APIFY,
            EP_PAID_IG_PROFILE,
            body={"usernames": [clean_target], "includeAboutSection": True},
            wait_sec=45,
            timeout=55,
            binary_fn=binary_fn,
            runner=paid_runner,
        )
        if paid_out is not None:
            norm_paid = _normalize_apify_ig_profile(paid_out) if paid_out else None
            _emit_paid_cost(
                cost_callback,
                PAID_PROVIDER_APIFY,
                EP_PAID_IG_PROFILE,
                EST_COST_IG_PROFILE_APIFY,
                bool(norm_paid),
            )
            if norm_paid:
                return norm_paid
    if st != 200 or not payload:
        return None
    return _normalize_profile(payload, platform="instagram")


def fetch_instagram_reels_free(
    handle: str,
    *,
    limit: int = 3,
    lane: str = "contact_waterfall",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    """Fetch recent Instagram reels via free Monid `sft` `/free/instagram/reels`."""
    target = _clean_handle(handle)[:200]
    if not target:
        return None
    lim = max(1, min(25, int(limit)))
    st, payload = run_monid_free_status(
        EP_IG_REELS,
        {"handle": target, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    return _normalize_post_list_payload(
        payload,
        platform="instagram",
        list_keys=("reels", "posts", "videos", "items"),
    )


def fetch_x_profile_free(
    handle: str,
    *,
    lane: str = "follower_graph",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    target = _clean_handle(handle)[:200]
    if not target:
        return None
    st, payload = run_monid_free_status(
        EP_X_PROFILE,
        {"handle": target},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    return _normalize_profile(payload, platform="x")


def fetch_x_followers_free(
    handle: str,
    *,
    limit: int = 50,
    lane: str = "follower_graph",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    target = _clean_handle(handle)[:200]
    if not target:
        return None
    lim = max(1, min(50, int(limit)))
    st, payload = run_monid_free_status(
        EP_X_FOLLOWERS,
        {"handle": target, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    raw_list: list[Any] = []
    for key in ("followers", "users", "accounts", "items"):
        cand = payload.get(key)
        if isinstance(cand, list):
            raw_list = cand
            break
    if not raw_list:
        return None
    norm_followers: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        norm = _normalize_profile(dict(item), platform="x")
        if norm:
            norm_followers.append(norm)
    if not norm_followers:
        return None
    out = dict(payload)
    out["followers"] = norm_followers
    return out


def search_tiktok_free(
    query: str,
    *,
    limit: int = 10,
    max_age_days: int = DEFAULT_MAX_VIDEO_AGE_DAYS,
    lane: str = "discovery_tt_yt",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    q = " ".join(str(query or "").split())[:200].strip()
    if not q:
        return None
    lim = max(1, min(20, int(limit)))
    st, payload = run_monid_free_status(
        EP_TIKTOK_SEARCH,
        {"query": q, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    norm = _normalize_post_list_payload(payload, platform="tiktok", list_keys=("videos", "posts", "items"))
    if norm and isinstance(norm.get("videos"), list):
        norm["videos"] = filter_videos_by_age(norm["videos"], max_age_days=max_age_days)
    return norm


def fetch_tiktok_videos_free(
    handle: str,
    *,
    limit: int = 3,
    lane: str = "discovery_tt_yt",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
    allow_paid_fallback: bool | None = None,
    budget_guard_fn: Callable[[str, str, float], bool] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
    paid_runner: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Fetch recent TikTok profile videos via `sft /free/tiktok/videos`, falling back to `litescrape /tiktok/profile-videos`."""
    target = _clean_handle(handle)[:200]
    if not target:
        return None
    unique_id = _clean_social_username(target, platform="tiktok") or target
    lim = max(1, min(25, int(limit)))
    st, payload = run_monid_free_status(
        EP_TIKTOK_VIDEOS,
        {"handle": target, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st == 429 and _is_paid_social_fallback_allowed(
        allow_paid_fallback=allow_paid_fallback,
        runner=runner,
        budget_guard_fn=budget_guard_fn,
        provider=PAID_PROVIDER_LITESCRAPE,
        endpoint=EP_PAID_TIKTOK_PROFILE_VIDEOS,
        estimated_cost=EST_COST_TIKTOK_LITESCRAPE,
    ):
        paid_out = _run_monid_cli(
            PAID_PROVIDER_LITESCRAPE,
            EP_PAID_TIKTOK_PROFILE_VIDEOS,
            query={"unique_id": unique_id},
            wait_sec=35,
            timeout=45,
            binary_fn=binary_fn,
            runner=paid_runner,
        )
        if paid_out is not None:
            norm_paid = (
                _normalize_post_list_payload(
                    paid_out,
                    platform="tiktok",
                    list_keys=("videos", "aweme_list", "posts", "items", "data"),
                )
                if paid_out
                else None
            )
            _emit_paid_cost(
                cost_callback,
                PAID_PROVIDER_LITESCRAPE,
                EP_PAID_TIKTOK_PROFILE_VIDEOS,
                EST_COST_TIKTOK_LITESCRAPE,
                bool(norm_paid and (norm_paid.get("videos") or norm_paid.get("posts"))),
            )
            if norm_paid:
                return norm_paid
    if st != 200 or not payload:
        return None
    return _normalize_post_list_payload(
        payload,
        platform="tiktok",
        list_keys=("videos", "posts", "items"),
    )


def fetch_tiktok_profile_free(
    handle: str,
    *,
    lane: str = "contact_waterfall",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
    allow_paid_fallback: bool | None = None,
    budget_guard_fn: Callable[[str, str, float], bool] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
    paid_runner: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    target = _clean_handle(handle)[:200]
    if not target:
        return None
    unique_id = _clean_social_username(target, platform="tiktok") or target
    st, payload = run_monid_free_status(
        EP_TIKTOK_PROFILE,
        {"handle": target},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st == 429 and _is_paid_social_fallback_allowed(
        allow_paid_fallback=allow_paid_fallback,
        runner=runner,
        budget_guard_fn=budget_guard_fn,
        provider=PAID_PROVIDER_LITESCRAPE,
        endpoint=EP_PAID_TIKTOK_PROFILE_VIDEOS,
        estimated_cost=EST_COST_TIKTOK_LITESCRAPE,
    ):
        paid_out = _run_monid_cli(
            PAID_PROVIDER_LITESCRAPE,
            EP_PAID_TIKTOK_PROFILE_VIDEOS,
            query={"unique_id": unique_id},
            wait_sec=35,
            timeout=45,
            binary_fn=binary_fn,
            runner=paid_runner,
        )
        if paid_out is not None:
            norm_prof = _normalize_tiktok_profile_from_videos(paid_out, handle=unique_id) if paid_out else None
            _emit_paid_cost(
                cost_callback,
                PAID_PROVIDER_LITESCRAPE,
                EP_PAID_TIKTOK_PROFILE_VIDEOS,
                EST_COST_TIKTOK_LITESCRAPE,
                bool(norm_prof),
            )
            if norm_prof:
                return norm_prof
    if st != 200 or not payload:
        return None
    return _normalize_profile(payload, platform="tiktok")


def search_youtube_free(
    query: str,
    *,
    limit: int = 10,
    max_age_days: int = DEFAULT_MAX_VIDEO_AGE_DAYS,
    lane: str = "discovery_tt_yt",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
    allow_paid_fallback: bool | None = None,
    budget_guard_fn: Callable[[str, str, float], bool] | None = None,
    cost_callback: Callable[[str, str, float, bool], None] | None = None,
    paid_runner: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    q = " ".join(str(query or "").split())[:200].strip()
    if not q:
        return None
    lim = max(1, min(10, int(limit)))
    st, payload = run_monid_free_status(
        EP_YOUTUBE_SEARCH,
        {"query": q, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    norm: dict[str, Any] | None = None
    if st == 429 and _is_paid_social_fallback_allowed(
        allow_paid_fallback=allow_paid_fallback,
        runner=runner,
        budget_guard_fn=budget_guard_fn,
        provider=PAID_PROVIDER_LITESCRAPE,
        endpoint=EP_PAID_YOUTUBE_SEARCH,
        estimated_cost=EST_COST_YOUTUBE_LITESCRAPE,
    ):
        paid_out = _run_monid_cli(
            PAID_PROVIDER_LITESCRAPE,
            EP_PAID_YOUTUBE_SEARCH,
            query={"query": q},
            wait_sec=35,
            timeout=45,
            binary_fn=binary_fn,
            runner=paid_runner,
        )
        if paid_out is not None:
            norm = (
                _normalize_post_list_payload(
                    paid_out,
                    platform="youtube",
                    list_keys=("videos", "results", "items", "posts", "data"),
                )
                if paid_out
                else None
            )
            _emit_paid_cost(
                cost_callback,
                PAID_PROVIDER_LITESCRAPE,
                EP_PAID_YOUTUBE_SEARCH,
                EST_COST_YOUTUBE_LITESCRAPE,
                bool(norm and norm.get("videos")),
            )
    elif st == 200 and payload:
        norm = _normalize_post_list_payload(payload, platform="youtube", list_keys=("videos", "posts", "items"))
    if not norm:
        return None
    if isinstance(norm.get("videos"), list):
        norm["videos"] = filter_videos_by_age(norm["videos"], max_age_days=max_age_days)
    return norm


def fetch_youtube_channel_videos_free(
    channel: str,
    *,
    limit: int = 3,
    lane: str = "discovery_tt_yt",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    """Fetch recent YouTube channel videos via free Monid `sft` `/free/youtube/channel-videos`."""
    target = str(channel or "").strip()[:500]
    if len(target) < 2:
        return None
    lim = max(1, min(25, int(limit)))
    st, payload = run_monid_free_status(
        EP_YOUTUBE_CHANNEL_VIDEOS,
        {"channel": target, "limit": lim},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    return _normalize_post_list_payload(
        payload,
        platform="youtube",
        list_keys=("videos", "posts", "items"),
    )


def fetch_youtube_channel_free(
    channel: str,
    *,
    lane: str = "contact_waterfall",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    target = str(channel or "").strip()[:500]
    if len(target) < 2:
        return None
    st, payload = run_monid_free_status(
        EP_YOUTUBE_CHANNEL,
        {"channel": target},
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    return _normalize_profile(payload, platform="youtube")


def search_linkedin_free(
    *,
    title: str = "",
    company: str = "",
    location: str = "",
    keywords: str = "",
    limit: int = 10,
    lane: str = "contact_waterfall",
    runner: Callable[..., Any] | None = None,
    quota: MonidFreeQuota | None = None,
    binary_fn: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    body: dict[str, Any] = {"limit": max(1, min(10, int(limit)))}
    for key, val, max_len in (
        ("title", title, 120),
        ("company", company, 120),
        ("location", location, 120),
        ("keywords", keywords, 200),
    ):
        clean = " ".join(str(val or "").split())[:max_len].strip()
        if clean:
            body[key] = clean
    if len(body) == 1:  # only limit -> no search criteria
        return None
    st, payload = run_monid_free_status(
        EP_LINKEDIN_SEARCH,
        body,
        lane=lane,
        quota=quota,
        binary_fn=binary_fn,
        runner=runner,
    )
    if st != 200 or not payload:
        return None
    return payload


def _cli_smoke(quota: MonidFreeQuota) -> int:
    summary: dict[str, Any] = {"cost_usd": 0.0, "checks": {}}
    rd = search_reddit_free("SaaS", "UGC", limit=2, lane="social_x_reddit", quota=quota)
    summary["checks"]["reddit"] = {
        "count": len((rd or {}).get("posts") or []),
        "sample": [
            {"author": p.get("authorUsername"), "title": (p.get("title") or "")[:70]}
            for p in ((rd or {}).get("posts") or [])[:2]
        ],
    }

    st_x, x_res = search_x_free("need ugc creators", limit=2, lane="social_x_reddit", quota=quota)
    summary["checks"]["x"] = {
        "status": st_x,
        "count": len((x_res or {}).get("posts") or []),
        "sample": [
            {"author": p.get("authorUsername"), "url": p.get("url")}
            for p in ((x_res or {}).get("posts") or [])[:2]
        ],
    }

    tt = search_tiktok_free("saas founder ugc", limit=2, lane="discovery_tt_yt", quota=quota)
    summary["checks"]["tiktok"] = {
        "count": len((tt or {}).get("videos") or []),
        "sample": [
            {"author": v.get("authorUsername"), "views": v.get("views"), "url": v.get("url")}
            for v in ((tt or {}).get("videos") or [])[:2]
        ],
    }

    yt = search_youtube_free("ugc ads ecommerce", limit=2, lane="discovery_tt_yt", quota=quota)
    summary["checks"]["youtube"] = {
        "count": len((yt or {}).get("videos") or []),
        "sample": [
            {"author": v.get("authorUsername"), "title": (v.get("title") or "")[:70], "url": v.get("url")}
            for v in ((yt or {}).get("videos") or [])[:2]
        ],
    }

    ig = fetch_instagram_profile_free("gymshark", lane="contact_waterfall", quota=quota)
    summary["checks"]["instagram_profile"] = {
        "handle": (ig or {}).get("handle"),
        "followers": (ig or {}).get("followers"),
        "externalUrl": (ig or {}).get("externalUrl"),
    }

    summary["quota"] = quota.snapshot()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monid Free Social API (sft, $0.00/call) CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show Monid readiness and UTC free-tier quota snapshot")
    sub.add_parser("smoke", help="Run a 5-call multi-platform $0.00 live smoke test")

    p_x = sub.add_parser("search-x", help="Search X posts for free")
    p_x.add_argument("query")
    p_x.add_argument("--limit", type=int, default=5)

    p_rd = sub.add_parser("search-reddit", help="Search Reddit posts for free")
    p_rd.add_argument("query")
    p_rd.add_argument("--subreddit", default="")
    p_rd.add_argument("--limit", type=int, default=5)

    p_tt = sub.add_parser("search-tiktok", help="Search TikTok videos for free")
    p_tt.add_argument("query")
    p_tt.add_argument("--limit", type=int, default=5)

    p_yt = sub.add_parser("search-youtube", help="Search YouTube videos for free")
    p_yt.add_argument("query")
    p_yt.add_argument("--limit", type=int, default=5)

    p_ig = sub.add_parser("profile-ig", help="Fetch public Instagram profile for free")
    p_ig.add_argument("handle")

    p_xp = sub.add_parser("profile-x", help="Fetch public X profile for free")
    p_xp.add_argument("handle")

    p_li = sub.add_parser("search-linkedin", help="Search LinkedIn profiles for free")
    p_li.add_argument("--title", default="")
    p_li.add_argument("--company", default="")
    p_li.add_argument("--location", default="")
    p_li.add_argument("--keywords", default="")
    p_li.add_argument("--limit", type=int, default=5)

    args = parser.parse_args(argv)
    quota = get_default_quota()

    if args.cmd == "status":
        print(
            json.dumps(
                {
                    "monid_ready": check_monid_ready(),
                    "free_enabled": is_monid_free_enabled(),
                    "quota": quota.snapshot(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "smoke":
        return _cli_smoke(quota)

    out: Any = None
    if args.cmd == "search-x":
        st, payload = search_x_free(args.query, limit=args.limit, quota=quota)
        out = {"status": st, "payload": payload, "quota": quota.snapshot()}
    elif args.cmd == "search-reddit":
        out = {"payload": search_reddit_free(args.subreddit, args.query, limit=args.limit, quota=quota), "quota": quota.snapshot()}
    elif args.cmd == "search-tiktok":
        out = {"payload": search_tiktok_free(args.query, limit=args.limit, quota=quota), "quota": quota.snapshot()}
    elif args.cmd == "search-youtube":
        out = {"payload": search_youtube_free(args.query, limit=args.limit, quota=quota), "quota": quota.snapshot()}
    elif args.cmd == "profile-ig":
        out = {"payload": fetch_instagram_profile_free(args.handle, quota=quota), "quota": quota.snapshot()}
    elif args.cmd == "profile-x":
        out = {"payload": fetch_x_profile_free(args.handle, quota=quota), "quota": quota.snapshot()}
    elif args.cmd == "search-linkedin":
        out = {
            "payload": search_linkedin_free(
                title=args.title,
                company=args.company,
                location=args.location,
                keywords=args.keywords,
                limit=args.limit,
                quota=quota,
            ),
            "quota": quota.snapshot(),
        }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


for _mc_name in ("leadgen.monid_client", "monid_client", "scripts.monid_client"):
    _mc_mod = sys.modules.get(_mc_name)
    if _mc_mod is not None:
        if getattr(_mc_mod, "is_monid_free_enabled", None) is None:
            _mc_mod.is_monid_free_enabled = is_monid_free_enabled  # type: ignore[attr-defined]
        if getattr(_mc_mod, "run_monid_free_status", None) is None:
            _mc_mod.run_monid_free_status = run_monid_free_status  # type: ignore[attr-defined]


if __name__ == "__main__":
    raise SystemExit(main())
