#!/usr/bin/env python3
"""DM Online Activity Scoring & Real Social Freshness Checker.

Scores each decision-maker 0..100 (HOT_ACTIVE >=60 | ACTIVE 40-59 | GHOST_REJECT <40)
using verified email, LinkedIn recent posts, X recent posts/replies, IG reels,
optional Telegram last_seen status, and HLR-verified mobile phone.
Also exports `check_social_freshness_real` compatible with `sync_manual_outreach_sheet.py`.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import inspect
import re
from typing import Any

try:
    from leadgen.monid_free_social import (
        _clean_social_username,
        _extract_item_epoch,
        _parse_epoch_seconds,
        fetch_instagram_reels_free,
        is_monid_free_enabled,
        search_x_free,
    )
    from leadgen.treg_client import call_with_cost
except ImportError:  # pragma: no cover - direct script execution fallback
    from monid_free_social import (  # type: ignore[no-redef]
        _clean_social_username,
        _extract_item_epoch,
        _parse_epoch_seconds,
        fetch_instagram_reels_free,
        is_monid_free_enabled,
        search_x_free,
    )
    from treg_client import call_with_cost  # type: ignore[no-redef]

EST_COST_LINKEDIN_POSTS = 0.00099
EST_COST_ANYAPI_X_SEARCH = 0.00039

_EXTRA_DATE_KEYS = (
    "posted_at",
    "date",
    "taken_at_timestamp",
    "displayDate",
    "activity_time",
    "published_at",
    "relative_date",
    "time_ago",
    "time",
)
_POST_LIST_KEYS = ("posts", "reels", "videos", "tweets", "items", "results", "latestPosts")


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _invoke_treg(
    treg_fn: Callable[..., Any] | None,
    endpoint: str,
    *,
    method: str = "POST",
    data: dict[str, Any] | None = None,
    est_cost_usd: float = 0.0,
) -> tuple[int | None, dict[str, Any] | None, float]:
    if treg_fn is None:
        return call_with_cost(endpoint, method=method, data=data)
    try:
        sig = inspect.signature(treg_fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kw: dict[str, Any] = {}
        if has_varkw or "method" in params:
            kw["method"] = method
        if (has_varkw or "data" in params) and data is not None:
            kw["data"] = data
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


def _extract_posts_list(payload: Mapping[str, Any] | None) -> tuple[list[dict[str, Any]], bool]:
    """Return `(items, saw_explicit_collection)` from varied provider response envelopes."""
    if not isinstance(payload, Mapping) or not payload:
        return [], False
    containers: list[Mapping[str, Any]] = [payload]
    for wrap_k in ("output", "data", "result"):
        sub = payload.get(wrap_k)
        if isinstance(sub, Mapping):
            containers.append(sub)
            for inner_k in ("data", "result", "output"):
                inner = sub.get(inner_k)
                if isinstance(inner, Mapping):
                    containers.append(inner)
    for box in containers:
        for list_k in _POST_LIST_KEYS:
            cand = box.get(list_k)
            if isinstance(cand, list):
                return [dict(x) for x in cand if isinstance(x, Mapping)], True
    return [], False


def _extract_newest_age_days(items: list[dict[str, Any]], now_dt: datetime) -> float | None:
    newest_epoch: int | None = None
    for item in items:
        ep = _extract_item_epoch(item, now=now_dt)
        if ep is None:
            for key in _EXTRA_DATE_KEYS:
                if key in item:
                    allow_rel = key in {"relative_date", "time_ago", "time"}
                    ep = _parse_epoch_seconds(item.get(key), now=now_dt, allow_relative=allow_rel)
                    if ep is not None:
                        break
        if ep is not None and (newest_epoch is None or ep > newest_epoch):
            newest_epoch = ep
    if newest_epoch is None:
        return None
    return max(0.0, round((now_dt.timestamp() - newest_epoch) / 86400.0, 1))


def _clean_li_url_or_handle(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "linkedin.com/in/" in text.lower():
        return text
    slug = text.strip("/@")
    return f"https://www.linkedin.com/in/{slug}" if slug else ""


def _parse_tg_status(raw: Any) -> tuple[str, float | None, bool]:
    if raw is None:
        return "", None, False
    if isinstance(raw, str):
        return raw.strip().lower(), None, False
    if isinstance(raw, Mapping):
        status = str(raw.get("status") or raw.get("last_seen") or "").strip().lower()
        premium = bool(raw.get("premium") or raw.get("is_premium"))
        age_raw = raw.get("age_days") if raw.get("age_days") is not None else raw.get("last_seen_age_days")
        age_days: float | None = None
        if age_raw is not None and not isinstance(age_raw, bool):
            try:
                age_days = max(0.0, float(age_raw))
            except (TypeError, ValueError):
                age_days = None
        return status, age_days, premium
    return "", None, False


def _score_online_activity(
    *,
    email_verified: bool,
    li_age: float | None,
    x_age: float | None,
    ig_age: float | None,
    tg_status: str,
    tg_age: float | None,
    tg_premium: bool,
    hlr_mobile: bool,
) -> tuple[int, str, dict[str, int]]:
    breakdown: dict[str, int] = {}

    if email_verified:
        breakdown["email_verified"] = 30

    if li_age is not None:
        if li_age <= 7:
            breakdown["linkedin"] = 35
        elif li_age <= 30:
            breakdown["linkedin"] = 25
        elif li_age <= 60:
            breakdown["linkedin"] = 10

    if x_age is not None:
        if x_age <= 7:
            breakdown["x"] = 30
        elif x_age <= 30:
            breakdown["x"] = 20
        elif x_age <= 60:
            breakdown["x"] = 8

    tg_pts = 0
    if tg_status in {"online", "recently"}:
        tg_pts = 35
    elif tg_status in {"last_week", "lastweek"} or (tg_age is not None and tg_age <= 7):
        tg_pts = 25
    elif tg_age is not None and tg_age <= 14:
        tg_pts = 15
    if tg_pts > 0 and tg_premium:
        tg_pts += 5
    if tg_pts > 0:
        breakdown["telegram"] = tg_pts

    if ig_age is not None:
        if ig_age <= 14:
            breakdown["instagram"] = 20
        elif ig_age <= 30:
            breakdown["instagram"] = 10

    if hlr_mobile:
        breakdown["mobile_hlr"] = 15

    score = min(100, sum(breakdown.values()))
    if score >= 60:
        tier = "HOT_ACTIVE"
    elif score >= 40:
        tier = "ACTIVE"
    else:
        tier = "GHOST_REJECT"
    return score, tier, breakdown


def _pick_best_channel(
    *,
    email_verified: bool,
    email_present_not_invalid: bool,
    li_age: float | None,
    x_age: float | None,
    ig_age: float | None,
    tg_status: str,
    tg_age: float | None,
    wa_usable: bool,
    hlr_mobile: bool = False,
) -> str:
    fresh_social: list[tuple[float, str]] = []
    if tg_status in {"online", "recently"}:
        fresh_social.append((0.0, "telegram"))
    elif tg_status in {"last_week", "lastweek"}:
        fresh_social.append((5.0, "telegram"))
    elif tg_age is not None and tg_age <= 14:
        fresh_social.append((tg_age, "telegram"))
    if li_age is not None and li_age <= 30:
        fresh_social.append((li_age, "linkedin"))
    if x_age is not None and x_age <= 30:
        fresh_social.append((x_age, "x"))
    if ig_age is not None and ig_age <= 30:
        fresh_social.append((ig_age, "instagram"))
    if fresh_social:
        fresh_social.sort(key=lambda pair: pair[0])
        return fresh_social[0][1]
    if wa_usable:
        return "whatsapp"
    if hlr_mobile:
        return "phone_call"
    if email_verified:
        return "email"
    older_social: list[tuple[float, str]] = []
    if li_age is not None and li_age <= 60:
        older_social.append((li_age, "linkedin"))
    if x_age is not None and x_age <= 60:
        older_social.append((x_age, "x"))
    if older_social:
        older_social.sort(key=lambda pair: pair[0])
        return older_social[0][1]
    if email_present_not_invalid:
        return "email"
    return ""


def check_dm_online_activity(
    dm: Mapping[str, Any],
    *,
    treg_fn: Callable[..., Any] | None = None,
    monid_fn: Callable[..., Any] | None = None,
    tg_status_fn: Callable[[str], Any] | None = None,
    allow_paid: bool = True,
    budget_cap_usd: float = 0.02,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Score a DM's real online recency & channel reachability (0..100)."""
    now_dt = _utc_now(now)
    cap = max(0.0, float(budget_cap_usd))
    spent = 0.0

    contacts = dm.get("contacts") if isinstance(dm.get("contacts"), Mapping) else {}
    email = str(contacts.get("email") or dm.get("work_email") or dm.get("email") or "").strip()
    email_status = str(contacts.get("email_verif_status") or dm.get("email_verif_status") or "").strip().lower()
    email_verified = bool(email and email_status in {"valid", "catchall_verified", "catchall_verified_bb"})
    email_not_invalid = bool(email and email_status != "invalid")

    li_raw = str(contacts.get("linkedin") or dm.get("founder_linkedin") or dm.get("linkedin") or "").strip()
    li_url = _clean_li_url_or_handle(li_raw)
    x_raw = str(contacts.get("x") or dm.get("founder_x") or dm.get("x") or "").strip()
    x_handle = _clean_social_username(x_raw, platform="x") if x_raw else ""
    ig_raw = str(contacts.get("ig") or dm.get("instagram_url") or dm.get("ig") or "").strip()
    ig_handle = _clean_social_username(ig_raw, platform="instagram") if ig_raw else ""
    tg_raw = str(contacts.get("tg") or dm.get("username") or dm.get("tg") or "").strip().lstrip("@")
    tg_handle = re.sub(r"^https?://(?:t\.me|telegram\.me)/", "", tg_raw, flags=re.I).strip("/@")

    wa_verif = contacts.get("whatsapp_verif") if isinstance(contacts.get("whatsapp_verif"), Mapping) else (
        dm.get("whatsapp_verif") if isinstance(dm.get("whatsapp_verif"), Mapping) else {}
    )
    hlr_mobile = bool(wa_verif.get("is_mobile") is True and not wa_verif.get("is_support_rejected"))
    wa_usable = bool(wa_verif.get("wa_usable") is True)

    li_age: float | None = None
    if li_url and allow_paid and (cap - spent) >= EST_COST_LINKEDIN_POSTS - 1e-9:
        st_li, li_payload, li_cost = _invoke_treg(
            treg_fn,
            "treg.linkedin.user.posts",
            method="POST",
            data={"linkedin_url": li_url, "limit": 5},
            est_cost_usd=EST_COST_LINKEDIN_POSTS,
        )
        spent += li_cost
        if st_li is not None and st_li < 400:
            items, _ = _extract_posts_list(li_payload)
            li_age = _extract_newest_age_days(items, now_dt)

    x_age: float | None = None
    if x_handle:
        x_payload: Mapping[str, Any] | None = None
        if monid_fn is not None:
            try:
                res = monid_fn("x", x_handle)
                x_payload = res if isinstance(res, Mapping) else None
            except Exception:
                x_payload = None
        elif is_monid_free_enabled():
            _st_x, res_x = search_x_free(
                f"from:{x_handle}",
                limit=5,
                lane="contact_waterfall",
                allow_paid_fallback=False,
            )
            x_payload = res_x if isinstance(res_x, Mapping) else None
        if x_payload:
            items, _ = _extract_posts_list(x_payload)
            x_age = _extract_newest_age_days(items, now_dt)

        if x_age is None and allow_paid and (cap - spent) >= EST_COST_ANYAPI_X_SEARCH - 1e-9:
            st_xp, xp_payload, xp_cost = _invoke_treg(
                treg_fn,
                "anyapi.x.search.posts",
                method="POST",
                data={"query": f"from:{x_handle}", "limit": 5, "queryType": "Latest"},
                est_cost_usd=EST_COST_ANYAPI_X_SEARCH,
            )
            spent += xp_cost
            if st_xp is not None and st_xp < 400:
                items, _ = _extract_posts_list(xp_payload)
                x_age = _extract_newest_age_days(items, now_dt)

    ig_age: float | None = None
    if ig_handle:
        ig_payload: Mapping[str, Any] | None = None
        if monid_fn is not None:
            try:
                res_ig = monid_fn("instagram", ig_handle)
                ig_payload = res_ig if isinstance(res_ig, Mapping) else None
            except Exception:
                ig_payload = None
        elif is_monid_free_enabled():
            ig_payload = fetch_instagram_reels_free(ig_handle, limit=3, lane="contact_waterfall")
        if ig_payload:
            items, _ = _extract_posts_list(ig_payload)
            ig_age = _extract_newest_age_days(items, now_dt)

    tg_status, tg_age, tg_premium = "", None, False
    if tg_handle and tg_status_fn is not None:
        try:
            tg_status, tg_age, tg_premium = _parse_tg_status(tg_status_fn(tg_handle))
        except Exception:
            tg_status, tg_age, tg_premium = "", None, False

    score, tier, breakdown = _score_online_activity(
        email_verified=email_verified,
        li_age=li_age,
        x_age=x_age,
        ig_age=ig_age,
        tg_status=tg_status,
        tg_age=tg_age,
        tg_premium=tg_premium,
        hlr_mobile=hlr_mobile,
    )
    best_channel = _pick_best_channel(
        email_verified=email_verified,
        email_present_not_invalid=email_not_invalid,
        li_age=li_age,
        x_age=x_age,
        ig_age=ig_age,
        tg_status=tg_status,
        tg_age=tg_age,
        wa_usable=wa_usable,
        hlr_mobile=hlr_mobile,
    )
    return {
        "online_score": score,
        "tier": tier,
        "online_tier": tier,
        "best_channel": best_channel,
        "score_breakdown": breakdown,
        "channel_ages_days": {
            "linkedin": li_age,
            "x": x_age,
            "instagram": ig_age,
            "telegram": tg_age,
        },
        "tg_status": tg_status,
        "tg_premium": tg_premium,
        "email_verified": email_verified,
        "hlr_mobile": hlr_mobile,
        "cost_usd": round(spent, 6),
    }


def check_social_freshness_real(
    platform: str,
    handle: str,
    *,
    max_age_days: int = 60,
    fetcher_fn: Callable[[str, str], Any] | None = None,
    profile_fetcher_fn: Callable[..., Any] | None = None,
    allow_paid_fallback: bool = True,
    budget_guard_fn: Callable[..., Any] | None = None,
    cost_callback: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Check real post freshness for X/Instagram/TikTok/LinkedIn using injected fetchers.

    Signature is directly compatible with `sync_manual_outreach_sheet._filter_social_candidates_by_freshness`.
    """
    plat = str(platform or "").strip().lower()
    clean_handle = _clean_social_username(str(handle or ""), platform=plat) or str(handle or "").strip().lstrip("@")
    base = {
        "status": "unknown",
        "fresh": None,
        "last_post_age_days": None,
        "platform": plat,
        "handle": clean_handle,
        "posts_checked": 0,
    }
    if not clean_handle or (fetcher_fn is None and profile_fetcher_fn is None):
        return base

    now_dt = _utc_now(now)
    payload: Any = None
    if fetcher_fn is not None:
        try:
            payload = fetcher_fn(plat, clean_handle)
        except Exception:
            payload = None

    items, saw_list = _extract_posts_list(payload if isinstance(payload, Mapping) else None)
    if (not payload or (not items and not saw_list)) and plat == "instagram" and profile_fetcher_fn is not None:
        try:
            prof_payload = profile_fetcher_fn(clean_handle)
        except Exception:
            prof_payload = None
        if isinstance(prof_payload, Mapping):
            payload = prof_payload
            items, saw_list = _extract_posts_list(prof_payload)

    if not isinstance(payload, Mapping):
        return base

    if not items:
        posts_count = payload.get("posts_count")
        if posts_count is None:
            posts_count = payload.get("media_count")
        if saw_list or posts_count == 0:
            return {
                **base,
                "status": "no_posts",
                "fresh": False,
                "posts_checked": 0,
            }
        return base

    age_days = _extract_newest_age_days(items, now_dt)
    if age_days is None:
        return {**base, "posts_checked": len(items)}

    is_fresh = age_days <= float(max_age_days)
    return {
        **base,
        "status": "fresh" if is_fresh else "stale_post",
        "fresh": is_fresh,
        "last_post_age_days": age_days,
        "posts_checked": len(items),
    }
