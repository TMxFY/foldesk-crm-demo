import argparse
import asyncio
import csv
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import inspect
import io
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import sqlite3
import sys
import threading
import time
from zoneinfo import ZoneInfo
from typing import Any

from app.accounts import (
    ORPHAN_DEAD_ACCOUNT_ERROR,
    _is_spambot_restriction_error,
    _load as load_account,
    _public as public_account,
    acquire_single_session_lease,
    increment_daily_sent,
    record_account_health_transition,
    release_single_session_lease,
)
from app.db import (
    DEFAULT_DB,
    ThreadSafeConnection,
    _ensure_column,
    as_dict,
    clean_tg_username,
    clean_tg_username_lookup,
    is_recipient_contacted_outreach,
    locked_conn,
    safe_int,
    sql_norm_tg_username_expr,
    utc_now,
    utc_today,
)


async def _run_db_off_loop(conn, fn, *args, use_lock: bool = True, **kwargs):
    """Run synchronous DB work in a worker thread when using ThreadSafeConnection."""

    def _runner():
        if use_lock:
            with locked_conn(conn):
                return fn(*args, **kwargs)
        return fn(*args, **kwargs)

    if isinstance(conn, ThreadSafeConnection):
        return await asyncio.to_thread(_runner)
    return _runner()

logger = logging.getLogger(__name__)
PREWARM_STORIES_TIMEOUT_SEC: float = 8.0
TG_MIN_COLD_INTERVAL_SECONDS: int = 2100  # 35 min
TG_MAX_COLD_INTERVAL_SECONDS: int = 3300  # 55 min
_DEFAULT_VPS_RO_PREFLIGHT_SESSION = "/opt/crmtg/data/scraper_sessions/phone_checker_1.session"
MAX_TG_PHONE_DIRECT_PER_ACCOUNT_DAY: int = 5
MAX_TG_SEND_TIMEOUT_RETRIES: int = 3
TG_PAID_STARS_REROUTED_ERROR = "tg_paid_stars_rerouted"
TG_NON_PRIVATE_BLOCKED_ERROR = "blocked_non_private_chat"
TG_PHONE_DIRECT_BLOCKED_ERROR = "tg_phone_direct_blocked_non_disposable"
TG_PREMIUM_REQUIRED_ERROR = "tg_premium_required_no_premium_account"
TG_RECIPIENT_SAFETY_SKIP_PREFIX = "tg_recipient_safety_skip"
WA_RECIPIENT_UNREGISTERED_SKIP_PREFIX = "wa_recipient_unregistered"
ICP_GUARD_ERROR = "Остановлено ICP-фильтром: нерелевантный профиль или пустой продукт"
QUARANTINED_SOURCE_ERROR = "Источник поставлен на авто-карантин из-за жалоб/низкого качества"
from app.inbox import (
    _cache_messages,
    _is_synthetic_peer_id,
    _record_lead_event_safe,
    stop_outreach_on_reply,
)
from app.telegram_gateway import _normalize_phone_e164, parse_spambot_details


def _import_tg_outreach_guards():
    try:
        return importlib.import_module("app.tg_outreach_guards")
    except ImportError:
        return None


def _is_tg_send_timeout_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, (TimeoutError, asyncio.TimeoutError)):
        return True
    blob = (
        f"{exc.__class__.__name__} "
        f"{cause.__class__.__name__ if cause is not None else ''} "
        f"{cause or ''} {exc}"
    ).casefold()
    return any(
        marker in blob
        for marker in (
            "таймаут отправки в telegram",
            "таймаут отправки по телефону",
            "таймаут отправки медиа",
            "таймаут",
            "timed out",
            "timedout",
            "timeout",
        )
    )


async def _tg_send_with_timeout_retry(
    send_coro_factory,
    *,
    max_retries: int = MAX_TG_SEND_TIMEOUT_RETRIES,
    base_delay_sec: float = 0.5,
    max_delay_sec: float = 4.0,
) -> dict:
    """Retry transient Telegram send timeouts with short jittered exponential backoff."""
    retries_allowed = max(0, int(max_retries))
    attempt = 0
    while True:
        try:
            return await send_coro_factory()
        except Exception as exc:
            if attempt >= retries_allowed or not _is_tg_send_timeout_error(exc):
                raise
            attempt += 1
            logger.warning(
                "Transient TG send timeout (retry %d/%d): %s",
                attempt,
                retries_allowed,
                exc,
            )
            if os.environ.get("CRMTG_FORCE_NO_JITTER") != "1":
                delay = min(float(max_delay_sec), float(base_delay_sec) * (2 ** (attempt - 1)))
                delay *= random.uniform(0.75, 1.25)
                if delay > 0:
                    await asyncio.sleep(delay)


def _guard_classify_account_sim_geo(phone: str | None) -> str:
    mod = _import_tg_outreach_guards()
    fn = getattr(mod, "classify_account_sim_geo", None) if mod is not None else None
    if callable(fn):
        return str(fn(phone) or "OTHER")
    raw = re.sub(r"[^\d+]", "", str(phone or "").strip())
    if raw and not raw.startswith("+"):
        raw = "+" + raw
    if not raw:
        return "OTHER"
    if raw.startswith("+888"):
        return "FRAGMENT"
    if raw.startswith("+998"):
        return "UZ"
    if raw.startswith("+90"):
        return "TR"
    if raw.startswith(("+971", "+966", "+974", "+965", "+973", "+968")):
        return "MENA"
    if raw.startswith(("+7", "+375")):
        return "CIS"
    if raw.startswith("+1"):
        return "US"
    if raw.startswith(
        (
            "+44",
            "+49",
            "+33",
            "+34",
            "+31",
            "+48",
            "+381",
            "+39",
            "+351",
            "+46",
            "+45",
            "+43",
            "+41",
            "+32",
            "+353",
            "+420",
        )
    ):
        return "EU"
    return "OTHER"


def _campaign_has_kv_or_json_flag(
    conn, camp: Mapping[str, Any], *, field_name: str, kv_prefix: str
) -> bool:
    if camp.get(field_name):
        return True
    for raw_key in ("custom_step_templates_json", "extra_json", "settings"):
        raw_val = camp.get(raw_key)
        if not raw_val:
            continue
        try:
            parsed = json.loads(raw_val) if isinstance(raw_val, str) else raw_val
            if isinstance(parsed, Mapping) and parsed.get(field_name):
                return True
        except (TypeError, ValueError):
            logger.debug("Invalid %s while checking %s", raw_key, field_name)
    cid = safe_int(camp.get("id"))
    if cid is not None and conn is not None:
        try:
            row = conn.execute(
                "SELECT value FROM kv_settings WHERE key = ?",
                (f"{kv_prefix}:{cid}",),
            ).fetchone()
            if row is not None and str(row["value"] or "").strip().lower() in ("1", "true", "yes"):
                return True
        except sqlite3.Error as exc:
            logger.debug("Failed reading %s kv for %s: %s", kv_prefix, cid, exc)
    return False


def _campaign_allows_cis_sim_override(conn, camp: Mapping[str, Any]) -> bool:
    return _campaign_has_kv_or_json_flag(
        conn, camp, field_name="allow_cis_sim_for_en", kv_prefix="campaign_allow_cis_sim"
    )


def _campaign_blocks_cis_sim(conn, camp: Mapping[str, Any]) -> bool:
    return _campaign_has_kv_or_json_flag(
        conn, camp, field_name="block_cis_sim_for_en", kv_prefix="campaign_block_cis_sim"
    )


def _is_cis_geo_restricted_campaign(conn, camp: Mapping[str, Any]) -> bool:
    """Return True only when an EN / GCC / MENA campaign explicitly opts into blocking +7 CIS SIMs."""
    if not _campaign_blocks_cis_sim(conn, camp):
        return False
    if _campaign_allows_cis_sim_override(conn, camp):
        return False
    seg = str(camp.get("segment") or "").strip().lower()
    lang = str(camp.get("language") or "").strip().lower()
    prof = str(camp.get("copy_profile") or "").strip().lower()
    name = str(camp.get("name") or "").strip().lower()
    if seg in ("whale", "gcc_mena"):
        return True
    if lang == "ar" or lang == "en" or lang.startswith(("en-", "en_", "ar-", "ar_")):
        return True
    if prof in ("whale_mass", "whale_egobreak", "whale_ab", "gcc_mena_ar", "gcc_mena_en"):
        return True
    if re.search(r"\bwhales?\b|\bgcc\b|\bmena\b", name):
        return True
    return False


def _guard_is_account_geo_allowed_for_campaign(
    account: Mapping[str, Any], campaign: Mapping[str, Any]
) -> tuple[bool, str]:
    mod = _import_tg_outreach_guards()
    fn = getattr(mod, "is_account_geo_allowed_for_campaign", None) if mod is not None else None
    if callable(fn):
        ok, reason = fn(dict(account), dict(campaign))
        return bool(ok), str(reason or "")
    sim_geo = _guard_classify_account_sim_geo(account.get("phone"))
    if sim_geo != "CIS":
        return True, "ok"
    if campaign.get("allow_cis_sim_for_en"):
        return True, "cis_override"
    if not campaign.get("block_cis_sim_for_en"):
        return True, "ok"
    seg = str(campaign.get("segment") or "").strip().lower()
    lang = str(campaign.get("language") or "").strip().lower()
    name = str(campaign.get("name") or "").strip().lower()
    if (
        seg in ("whale", "gcc_mena")
        or lang in ("en", "ar")
        or bool(re.search(r"\bwhales?\b|\bgcc\b|\bmena\b", name))
    ):
        return False, "cis_sim_blocked_for_en_gcc"
    return True, "ok"


def _guard_is_private_human_tg_target(entity_or_meta: Mapping[str, Any]) -> tuple[bool, str]:
    mod = _import_tg_outreach_guards()
    fn = getattr(mod, "is_private_human_tg_target", None) if mod is not None else None
    if callable(fn):
        ok, reason = fn(dict(entity_or_meta))
        return bool(ok), str(reason or "")
    peer_type = str(
        entity_or_meta.get("peer_type") or entity_or_meta.get("tg_entity_type") or ""
    ).strip().lower()
    if peer_type and peer_type not in ("user", "private"):
        return False, f"non_private_peer_type:{peer_type}"
    for flag in (
        "is_channel",
        "is_broadcast",
        "broadcast",
        "is_megagroup",
        "megagroup",
        "is_group",
        "is_bot",
        "bot",
        "deleted",
        "is_deleted",
        "unverified_guess",
        "is_guessed",
        "guessed",
        "heuristic_guess",
        "handle_guessed",
    ):
        if entity_or_meta.get(flag):
            return False, f"blocked_flag:{flag}"
    for ver_flag in ("username_verified", "handle_verified"):
        if entity_or_meta.get(ver_flag) is False:
            return False, "blocked_unverified_guess"
    raw_uname = str(entity_or_meta.get("username") or "").strip()
    clean_u = raw_uname.lstrip("@").strip().lower()
    if clean_u:
        if clean_u.endswith("bot"):
            return False, "bot_username"
        if clean_u.startswith("+") or "joinchat" in clean_u or "/s/" in raw_uname.lower():
            return False, "channel_or_invite_link"
        if re.search(
            r"(?:official(?:community|channel|group|chat|news|announcements)?|"
            r"_(?:channel|community|group|chat|news|broadcast|announcements|megagroup|supergroup|updates))$",
            clean_u,
            re.IGNORECASE,
        ):
            return False, "blocked_non_private_chat"
    raw_tid = entity_or_meta.get("telegram_user_id")
    if raw_tid is not None and not isinstance(raw_tid, bool):
        try:
            if int(raw_tid) < 0:
                return False, "negative_group_or_channel_peer_id"
        except (TypeError, ValueError):
            logger.debug("Non-int telegram_user_id in private check: %r", raw_tid)
    return True, "ok"


def _guard_evaluate_contact_requirement(req_info: Mapping[str, Any] | None) -> dict[str, Any]:
    info = dict(req_info or {})
    mod = _import_tg_outreach_guards()
    fn = getattr(mod, "evaluate_contact_requirement", None) if mod is not None else None
    if callable(fn):
        res = fn(info)
        if isinstance(res, Mapping):
            return dict(res)
    kind = str(info.get("kind") or "unknown").strip().lower()
    try:
        stars_amount = max(0, int(info.get("stars_amount") or 0))
    except (TypeError, ValueError):
        stars_amount = 0
    if kind == "paid_stars" or stars_amount > 0:
        return {
            "action": "reroute_multichannel",
            "reason": TG_PAID_STARS_REROUTED_ERROR,
            "stars_amount": stars_amount,
        }
    if kind == "premium_only":
        return {
            "action": "require_premium",
            "reason": "tg_premium_only",
            "stars_amount": 0,
        }
    return {
        "action": "send",
        "reason": "free_or_unknown",
        "stars_amount": 0,
    }


def _guard_is_phone_direct_allowed_on_account(account: Mapping[str, Any]) -> tuple[bool, str]:
    mod = _import_tg_outreach_guards()
    fn = getattr(mod, "is_phone_direct_allowed_on_account", None) if mod is not None else None
    if callable(fn):
        ok, reason = fn(dict(account))
        return bool(ok), str(reason or "")
    scope = str(account.get("access_scope") or "").strip().lower()
    if scope == "phone_disposable":
        return True, "phone_disposable"
    return False, TG_PHONE_DIRECT_BLOCKED_ERROR


def _guard_failover_dead_account_pending(
    conn, dead_account_id: int, *, now_iso: str | None = None
) -> dict[str, Any]:
    mod = _import_tg_outreach_guards()
    fn = getattr(mod, "failover_dead_account_pending", None) if mod is not None else None
    if callable(fn):
        return dict(fn(conn, int(dead_account_id), now_iso=now_iso))
    now_ts = now_iso or utc_now()
    dead_id = int(dead_account_id)
    pending_rows = conn.execute(
        """
        SELECT id, campaign_id
        FROM campaign_recipients
        WHERE assigned_account_id = ?
          AND COALESCE(current_step, 0) = 0
          AND status IN ('pending', 'queued')
        ORDER BY id ASC
        """,
        (dead_id,),
    ).fetchall()
    if not pending_rows:
        return {
            "dead_account_id": dead_id,
            "reassigned": 0,
            "unassigned": 0,
            "by_target_account": {},
        }
    reassigned = 0
    unassigned = 0
    by_target: dict[str, int] = {}
    camp_cache: dict[int, dict[str, Any]] = {}
    pool_cache: dict[int, list[dict[str, Any]]] = {}
    rr_idx: dict[int, int] = {}
    for prow in pending_rows:
        rid = int(prow["id"])
        cid = int(prow["campaign_id"])
        if cid not in camp_cache:
            crow = conn.execute("SELECT * FROM campaigns WHERE id = ?", (cid,)).fetchone()
            camp_obj = as_dict(crow) if crow is not None else {}
            camp_cache[cid] = camp_obj
            raw_ids = _parse_account_ids(
                camp_obj.get("account_id"), camp_obj.get("account_ids_json")
            )
            geo_restricted = _is_cis_geo_restricted_campaign(conn, camp_obj) if camp_obj else False
            healthy_pool: list[dict[str, Any]] = []
            for aid in raw_ids:
                if int(aid) == dead_id:
                    continue
                try:
                    acc_row = load_account(conn, int(aid))
                except LookupError:
                    continue
                ok_el, _ = is_account_eligible_for_outreach(acc_row, allow_spambot_warm=False)
                if not ok_el:
                    continue
                if geo_restricted and str(acc_row.get("provider") or "telegram").lower() == "telegram":
                    camp_for_geo = camp_obj if camp_obj.get("block_cis_sim_for_en") else {**camp_obj, "block_cis_sim_for_en": True}
                    geo_ok, _ = _guard_is_account_geo_allowed_for_campaign(acc_row, camp_for_geo)
                    if not geo_ok:
                        continue
                lim = _coerce_outreach_daily_limit(acc_row.get("daily_limit"), 20)
                sent_t = get_account_global_sent_today(conn, int(aid), acc_raw=acc_row)
                if sent_t < lim:
                    healthy_pool.append(
                        {"id": int(aid), "remaining": lim - sent_t, "assigned": 0}
                    )
            pool_cache[cid] = healthy_pool
            rr_idx[cid] = 0
        pool = [p for p in pool_cache[cid] if p["remaining"] > p["assigned"]]
        if not pool:
            conn.execute(
                "UPDATE campaign_recipients SET assigned_account_id = NULL, updated_at = ? WHERE id = ?",
                (now_ts, rid),
            )
            unassigned += 1
            continue
        idx = rr_idx[cid] % len(pool)
        target = pool[idx]
        rr_idx[cid] += 1
        target["assigned"] += 1
        target_id = int(target["id"])
        conn.execute(
            "UPDATE campaign_recipients SET assigned_account_id = ?, updated_at = ? WHERE id = ?",
            (target_id, now_ts, rid),
        )
        reassigned += 1
        by_target[str(target_id)] = by_target.get(str(target_id), 0) + 1
    conn.commit()
    return {
        "dead_account_id": dead_id,
        "reassigned": reassigned,
        "unassigned": unassigned,
        "by_target_account": by_target,
    }


def _guard_detect_and_cooldown_unread_drop(
    conn,
    *,
    min_sends: int = 15,
    drop_ratio: float = 0.50,
    cooldown_hours: int = 72,
) -> list[int]:
    mod = _import_tg_outreach_guards()
    fn = getattr(mod, "detect_and_cooldown_unread_drop", None) if mod is not None else None
    if callable(fn):
        res = fn(
            conn,
            min_sends=min_sends,
            drop_ratio=drop_ratio,
            cooldown_hours=cooldown_hours,
        )
        return [int(x) for x in (res or ())]
    return []


def _is_account_tg_premium(conn, account_raw: Mapping[str, Any]) -> bool:
    if not isinstance(account_raw, Mapping):
        return False
    raw_prem = account_raw.get("is_premium")
    if isinstance(raw_prem, bool) and raw_prem:
        return True
    if raw_prem is not None and str(raw_prem).strip().lower() in ("1", "true", "yes"):
        return True
    if "premium" in str(account_raw.get("access_scope") or "").strip().lower():
        return True
    aid = safe_int(account_raw.get("id"))
    if aid is not None and conn is not None:
        try:
            row = conn.execute(
                "SELECT value FROM kv_settings WHERE key = ?",
                (f"account_is_premium:{aid}",),
            ).fetchone()
            if row is not None and str(row["value"] or "").strip().lower() in ("1", "true", "yes"):
                return True
        except sqlite3.Error as exc:
            logger.debug("Failed checking account_is_premium kv for %s: %s", aid, exc)
    return False


def _extract_recipient_tg_target_meta(rec: Mapping[str, Any]) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "username": rec.get("username"),
        "telegram_user_id": rec.get("telegram_user_id"),
        "phone": rec.get("phone"),
    }
    raw_extra = rec.get("extra_json")
    if raw_extra:
        meta["extra_json"] = raw_extra
        try:
            extra = json.loads(raw_extra) if isinstance(raw_extra, str) else raw_extra
            if isinstance(extra, Mapping):
                for key in (
                    "peer_type",
                    "entity_type",
                    "chat_type",
                    "tg_entity_type",
                    "is_channel",
                    "is_group",
                    "is_broadcast",
                    "broadcast",
                    "is_megagroup",
                    "megagroup",
                    "is_bot",
                    "bot",
                    "deleted",
                    "is_deleted",
                    "unverified_guess",
                    "is_guessed",
                    "guessed",
                    "heuristic_guess",
                    "handle_guessed",
                    "username_verified",
                    "handle_verified",
                    "username_source",
                    "handle_source",
                    "verification_status",
                ):
                    if key in extra:
                        meta[key] = extra[key]
        except (TypeError, ValueError):
            logger.debug("Malformed extra_json on recipient %r", rec.get("id"))
    for key in (
        "peer_type",
        "entity_type",
        "chat_type",
        "tg_entity_type",
        "is_channel",
        "is_group",
        "is_broadcast",
        "is_megagroup",
        "is_bot",
        "deleted",
        "unverified_guess",
        "is_guessed",
        "username_verified",
        "handle_verified",
        "username_source",
        "handle_source",
        "verification_status",
    ):
        if key in rec and rec.get(key) is not None:
            meta[key] = rec.get(key)
    return meta


def is_cold_email_enabled() -> bool:
    """Cold Email (Warmbly) is disabled by default until explicitly enabled via CRMTG_COLD_EMAIL_ENABLED=1."""
    return os.environ.get("CRMTG_COLD_EMAIL_ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _is_wa_cold_phone_eligible(phone: str | None) -> bool:
    """Return True iff `phone` is non-empty and allowed for cold WA."""
    raw = str(phone or "").strip()
    if not raw:
        return False
    digits = re.sub(r"\D", "", raw)
    while True:
        if digits.startswith("011") and len(digits) >= 13:
            digits = digits[3:]
            continue
        if digits.startswith("00") and len(digits) >= 12:
            digits = digits[2:]
            continue
        break
    if not digits:
        return False
    if str(os.getenv("CRMTG_BLOCK_US_COLD_WA") or "0").strip().lower() not in ("1", "true", "yes", "on"):
        return True
    compact = re.sub(r"[\s\-().]+", "", raw)
    has_plus_one = compact.startswith(("+1", "+001", "+0111"))
    is_nanpa = (len(digits) == 11 and digits.startswith("1")) or (
        has_plus_one and len(digits) >= 10 and digits.startswith("1")
    )
    return not is_nanpa


def _enqueue_paid_stars_multichannel_fallback(
    conn,
    rec: Mapping[str, Any],
    *,
    stars_amount: int = 0,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Enqueue a TG Paid-Stars-blocked lead into WA / X-sidecar / bridge fallback ($0 Stars, Cold Email off by default)."""
    ts = now_iso or utc_now()
    lead_id = safe_int(rec.get("lead_id"))
    email = ""
    phone = str(rec.get("phone") or "").strip()
    x_handle = ""
    extra: dict[str, Any] = {}
    raw_extra = rec.get("extra_json")
    if raw_extra:
        try:
            parsed = json.loads(raw_extra) if isinstance(raw_extra, str) else raw_extra
            if isinstance(parsed, Mapping):
                extra = dict(parsed)
        except (TypeError, ValueError):
            extra = {}
    email = str(extra.get("email") or rec.get("email") or "").strip()
    x_handle = str(
        extra.get("x_handle") or extra.get("twitter_handle") or extra.get("twitter_url") or ""
    ).strip()

    if lead_id is not None:
        try:
            lcols = _table_columns_set(conn, "leads")
            sel_cols = ["id", "name", "company", "phone", "note", "url"]
            for opt_col in ("email", "twitter_url", "x_handle"):
                if opt_col in lcols:
                    sel_cols.append(opt_col)
            lrow = conn.execute(
                f"SELECT {', '.join(sel_cols)} FROM leads WHERE id = ?",
                (lead_id,),
            ).fetchone()
            if lrow is not None:
                ld = as_dict(lrow)
                if not email and ld.get("email"):
                    email = str(ld["email"]).strip()
                if not phone and ld.get("phone"):
                    phone = str(ld["phone"]).strip()
                if not x_handle and (ld.get("x_handle") or ld.get("twitter_url")):
                    x_handle = str(ld.get("x_handle") or ld.get("twitter_url") or "").strip()
        except sqlite3.Error as exc:
            logger.debug("Fallback lead lookup failed for lead_id=%s: %s", lead_id, exc)

    fallback_channels: list[str] = []
    warmbly_result: dict[str, Any] | None = None
    # Priority 1: live messenger channels (WhatsApp non-US -> X DM Maritime sidecar queue)
    wa_phone_eligible = _is_wa_cold_phone_eligible(phone)
    if wa_phone_eligible:
        fallback_channels.append("whatsapp")
    if x_handle:
        fallback_channels.append("x_dm")
    # Priority 2: email-only (or US-blocked +1 phone + email) leads -> bridge enrichment + email_backlog
    # Cold Email (Warmbly) is invoked ONLY when CRMTG_COLD_EMAIL_ENABLED=1.
    if email:
        if not wa_phone_eligible and not x_handle:
            fallback_channels.append("messenger_bridge_enrichment")
        fallback_channels.append("email_backlog")
        warmbly_result = {
            "skipped": True,
            "reason": "warmbly_removed",
            "backlog": "email_backlog",
        }
    if not fallback_channels:
        fallback_channels.append("multichannel_research")

    queue_entry = {
        "recipient_id": safe_int(rec.get("id")),
        "lead_id": lead_id,
        "username": rec.get("username"),
        "company": rec.get("company"),
        "email": email or None,
        "phone": phone or None,
        "x_handle": x_handle or None,
        "stars_amount": int(stars_amount or 0),
        "fallback_channels": fallback_channels,
        "rerouted_at": ts,
    }
    try:
        existing_raw = _get_kv(conn, "wave_c_paid_stars_reroute_queue", "[]")
        try:
            existing_q = json.loads(existing_raw or "[]")
            if not isinstance(existing_q, list):
                existing_q = []
        except (TypeError, ValueError):
            existing_q = []
        existing_q.append(queue_entry)
        _set_kv(
            conn,
            "wave_c_paid_stars_reroute_queue",
            json.dumps(existing_q[-500:], ensure_ascii=False),
        )
    except sqlite3.Error as exc:
        logger.debug("Could not persist paid-stars reroute queue entry: %s", exc)

    if lead_id is not None:
        _record_lead_event_safe(
            conn,
            lead_id=lead_id,
            event_type=TG_PAID_STARS_REROUTED_ERROR,
            title="TG Paid Stars ($0 policy) — лид перенаправлен в мультиканал",
            meta={
                "stars_amount": int(stars_amount or 0),
                "fallback_channels": fallback_channels,
                "username": rec.get("username"),
            },
            now=ts,
        )
    return {
        "rerouted": True,
        "fallback_channels": fallback_channels,
        "warmbly": warmbly_result,
    }


def _ensure_variant_key_column(conn) -> bool:
    try:
        cols = _table_columns_set(conn, "campaign_recipients")
        if "variant_key" in cols:
            return True
        conn.execute("ALTER TABLE campaign_recipients ADD COLUMN variant_key TEXT")
        conn.commit()
        return True
    except sqlite3.Error as exc:
        logger.debug("Unable to ensure variant_key column: %s", exc)
        return False


def assign_stratified_variant(
    conn,
    campaign_id: int,
    account_id: int,
    variants: tuple[str, ...] = ("A", "B"),
) -> str:
    """Evenly assign A/B variant_key via stratified round-robin within each (campaign_id, account_id)."""
    clean_variants = tuple(
        str(v).strip() for v in (variants or ("A", "B")) if str(v or "").strip()
    )
    if not clean_variants:
        clean_variants = ("A", "B")

    cid = int(campaign_id)
    aid = int(account_id)
    has_vcol = _ensure_variant_key_column(conn)

    counts: dict[str, int] = {v: 0 for v in clean_variants}
    if has_vcol:
        placeholders = ",".join("?" for _ in clean_variants)
        rows = conn.execute(
            f"""
            SELECT variant_key, COUNT(*) AS cnt
            FROM campaign_recipients
            WHERE campaign_id = ?
              AND COALESCE(sent_account_id, assigned_account_id) = ?
              AND status != 'failed'
              AND variant_key IN ({placeholders})
            GROUP BY variant_key
            """,
            (cid, aid, *clean_variants),
        ).fetchall()
        for r in rows:
            vk = str(r["variant_key"] or "").strip()
            if vk in counts:
                counts[vk] = int(r["cnt"] or 0)

    cursor_key = f"ab_rr_cursor:{cid}:{aid}"
    raw_cursor = _get_kv(conn, cursor_key, "0")
    try:
        cursor = max(0, int(str(raw_cursor or "0").strip()))
    except (TypeError, ValueError):
        cursor = 0

    min_cnt = min(counts.values())
    n_var = len(clean_variants)
    chosen = clean_variants[cursor % n_var]
    for offset in range(n_var):
        cand = clean_variants[(cursor + offset) % n_var]
        if counts[cand] == min_cnt:
            chosen = cand
            break

    _set_kv(conn, cursor_key, str(cursor + 1))
    return chosen


def _is_ab_stratified_campaign(camp: Mapping[str, Any]) -> bool:
    prof = str(camp.get("copy_profile") or "").strip().lower()
    if prof in ("softugc_v3", "softugc_v3_ru"):
        return False
    raw_custom = camp.get("custom_step_templates_json")
    if raw_custom:
        try:
            parsed = json.loads(raw_custom) if isinstance(raw_custom, str) else raw_custom
            if isinstance(parsed, Mapping):
                if parsed.get("ab_test") is False or parsed.get("variant_b_enabled") is False:
                    return False
                if parsed.get("ab_test") or parsed.get("variant_b_enabled"):
                    return True
        except (TypeError, ValueError):
            pass
    lang = str(camp.get("language") or "en").strip().lower()
    if lang and lang not in ("en",):
        return False
    seg = str(camp.get("segment") or "").strip().lower()
    name = str(camp.get("name") or "").strip().lower()
    if seg == "whale" or prof in ("whale_mass", "whale_egobreak", "whale_ab"):
        return True
    if "whales" in name:
        return True
    return False


def _should_render_egobreak_variant_b(
    camp: Mapping[str, Any],
    step: Mapping[str, Any],
    rec: Mapping[str, Any],
    *,
    step_idx: int = 0,
) -> bool:
    del step, rec
    return step_idx in (0, 1, 2) and _is_ab_stratified_campaign(camp)


def _build_variant_b_steps(
    rec: Mapping[str, Any],
    *,
    provider: str = "telegram",
) -> tuple[str, str, str] | None:
    try:
        from leadgen.outreach_copy import build_egobreak_whale_sequence

        seq_b = build_egobreak_whale_sequence(rec, provider=provider)
    except ImportError:
        logger.debug("build_egobreak_whale_sequence unavailable; keeping Variant A copy")
        return None
    except Exception as ab_exc:
        logger.debug("Variant B render skipped: %s", ab_exc)
        return None
    s1 = _sanitize_legacy_brand(str(getattr(seq_b, "step1_text", "") or "").strip())
    s2 = _sanitize_legacy_brand(str(getattr(seq_b, "step2_text", "") or "").strip())
    s3 = _sanitize_legacy_brand(str(getattr(seq_b, "step3_text", "") or "").strip())
    if not s1 or _has_legacy_creatoros_brand(s1):
        return None
    if _has_legacy_creatoros_brand(s2):
        s2 = ""
    if _has_legacy_creatoros_brand(s3):
        s3 = ""
    return (s1, s2, s3)


def _guard_plan_a2a_warmup_pairs(
    conn,
    *,
    max_pairs: int = 5,
    warmup_days: int = 14,
    now_iso: str | None = None,
) -> list[dict[str, Any]]:
    mod = _import_tg_outreach_guards()
    if mod is not None and callable(getattr(mod, "plan_a2a_warmup_pairs", None)):
        res = mod.plan_a2a_warmup_pairs(
            conn,
            max_pairs=max_pairs,
            warmup_days=warmup_days,
            now_iso=now_iso,
        )
        return [dict(item) for item in (res or ()) if isinstance(item, Mapping)]
    return []


def _maybe_plan_a2a_warmup_tick(
    conn,
    *,
    now_dt: datetime | None = None,
    interval_minutes: int = 60,
    max_pairs: int = 5,
) -> list[dict[str, Any]]:
    eff_now = now_dt if isinstance(now_dt, datetime) else datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    else:
        eff_now = eff_now.astimezone(timezone.utc)
    last_raw = _get_kv(conn, "wave_c_a2a_warmup_last_plan", "")
    if last_raw:
        last_dt = _parse_iso_dt(last_raw)
        if last_dt is not None:
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            if (eff_now - last_dt).total_seconds() < max(1, int(interval_minutes)) * 60:
                return []
    now_iso = eff_now.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        pairs = _guard_plan_a2a_warmup_pairs(conn, max_pairs=max_pairs, now_iso=now_iso)
    except Exception as exc:
        logger.debug("plan_a2a_warmup_pairs tick skipped: %s", exc)
        return []
    _set_kv(conn, "wave_c_a2a_warmup_last_plan", now_iso)
    _set_kv(
        conn,
        "wave_c_a2a_warmup_last_pairs",
        json.dumps(
            {"planned_at": now_iso, "count": len(pairs), "pairs": pairs},
            ensure_ascii=False,
        ),
    )
    if pairs:
        logger.info(
            "Planned %d A2A warmup pair(s): %s",
            len(pairs),
            [(p.get("warmup_account_id"), p.get("partner_account_id")) for p in pairs],
        )
    conn.commit()
    return pairs


def _maybe_run_unread_drop_cooldown(
    conn,
    *,
    now_dt: datetime | None = None,
    interval_minutes: int = 30,
) -> list[int]:
    eff_now = now_dt if isinstance(now_dt, datetime) else datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    else:
        eff_now = eff_now.astimezone(timezone.utc)
    last_raw = _get_kv(conn, "wave_c_unread_drop_last_check", "")
    if last_raw:
        last_dt = _parse_iso_dt(last_raw)
        if last_dt is not None:
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            if (eff_now - last_dt).total_seconds() < max(1, int(interval_minutes)) * 60:
                return []
    cooled = _guard_detect_and_cooldown_unread_drop(conn)
    _set_kv(conn, "wave_c_unread_drop_last_check", eff_now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    conn.commit()
    return cooled


def _tg_phone_direct_kv_key(account_id: int, today_iso: str) -> str:
    return f"tg_phone_direct_sent:{int(account_id)}:{today_iso}"


def get_tg_phone_direct_sent_today(
    conn,
    account_id: int,
    *,
    today: str | None = None,
) -> int:
    """Return today's Telegram phone-direct sends count for one account from kv_settings."""
    eff_today = (today or "").strip() or utc_today()
    key = _tg_phone_direct_kv_key(int(account_id), eff_today)
    row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None or row["value"] is None:
        return 0
    try:
        return max(0, int(str(row["value"]).strip()))
    except (TypeError, ValueError):
        return 0


def _increment_tg_phone_direct_sent_today(
    conn,
    account_id: int,
    *,
    today: str | None = None,
) -> int:
    eff_today = (today or "").strip() or utc_today()
    key = _tg_phone_direct_kv_key(int(account_id), eff_today)
    now_ts = utc_now()
    with locked_conn(conn):
        cur_val = get_tg_phone_direct_sent_today(conn, int(account_id), today=eff_today)
        new_val = cur_val + 1
        conn.execute(
            """
            INSERT INTO kv_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(new_val), now_ts),
        )
        conn.commit()
        return new_val


def _is_tg_entity_resolution_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    cause = getattr(exc, "__cause__", None)
    blob = (
        f"{exc.__class__.__name__} "
        f"{cause.__class__.__name__ if cause is not None else ''} "
        f"{cause or ''} {exc}"
    ).casefold()
    return any(
        marker in blob
        for marker in (
            "could not find the input entity",
            "peeruser",
            "cannot find any entity corresponding to",
            "no user has ",
            "nobody is using this username",
            "usernameinvalid",
            "usernamenotoccupied",
        )
    )


def _sync_tg_phone_direct_identity(
    conn,
    *,
    account_id: int,
    dialog: dict,
    rec: dict,
    sent_res: Mapping[str, Any],
    now_ts: str,
) -> dict:
    """Sync real telegram_user_id and username returned by send_message_by_phone into dialogs/recipients/leads."""
    ret_uid_raw = sent_res.get("telegram_user_id")
    ret_uid: int | None = None
    if ret_uid_raw is not None and not isinstance(ret_uid_raw, bool):
        try:
            cand_uid = int(ret_uid_raw)
            if cand_uid > 0 and not _is_synthetic_peer_id(cand_uid):
                ret_uid = cand_uid
        except (TypeError, ValueError):
            ret_uid = None
    ret_uname = _clean_handle(sent_res.get("username"))

    cur_dlg = dict(dialog)
    dlg_id = safe_int(cur_dlg.get("id"))
    if dlg_id is not None and ret_uid is not None:
        cur_peer = safe_int(cur_dlg.get("peer_id"))
        if cur_peer != ret_uid:
            existing_real = conn.execute(
                "SELECT * FROM dialogs WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?",
                (int(account_id), ret_uid),
            ).fetchone()
            if existing_real is not None and int(existing_real["id"]) != dlg_id:
                real_dlg = as_dict(existing_real)
                old_msg_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM messages WHERE dialog_id = ?",
                        (dlg_id,),
                    ).fetchone()[0]
                    or 0
                )
                if old_msg_cnt == 0:
                    conn.execute(
                        "UPDATE leads SET dialog_id = ? WHERE dialog_id = ?",
                        (real_dlg["id"], dlg_id),
                    )
                    conn.execute("DELETE FROM dialogs WHERE id = ?", (dlg_id,))
                    cur_dlg = real_dlg
                    dlg_id = int(real_dlg["id"])
            else:
                try:
                    conn.execute(
                        "UPDATE dialogs SET peer_id = ?, updated_at = ? WHERE id = ?",
                        (ret_uid, now_ts, dlg_id),
                    )
                    cur_dlg["peer_id"] = ret_uid
                except sqlite3.IntegrityError:
                    pass

    if dlg_id is not None and ret_uname:
        conn.execute(
            """
            UPDATE dialogs
            SET username = ?, updated_at = ?
            WHERE id = ?
              AND (username IS NULL OR trim(username) = '' OR lower(username) != lower(?))
            """,
            (ret_uname, now_ts, dlg_id, ret_uname),
        )
        cur_dlg["username"] = ret_uname

    if ret_uid is not None and (
        rec.get("telegram_user_id") is None
        or _is_synthetic_peer_id(rec.get("telegram_user_id"))
        or safe_int(rec.get("telegram_user_id")) != ret_uid
    ):
        conn.execute(
            "UPDATE campaign_recipients SET telegram_user_id = ?, updated_at = ? WHERE id = ?",
            (ret_uid, now_ts, rec["id"]),
        )
        rec["telegram_user_id"] = ret_uid

    if ret_uname and (
        not _clean_handle(rec.get("username"))
        or (_clean_handle(rec.get("username")) or "").lower() != ret_uname.lower()
    ):
        conn.execute(
            "UPDATE campaign_recipients SET username = ?, updated_at = ? WHERE id = ?",
            (ret_uname, now_ts, rec["id"]),
        )
        rec["username"] = ret_uname

    lead_id_val = safe_int(rec.get("lead_id"))
    if lead_id_val is not None:
        if ret_uid is not None:
            try:
                conn.execute(
                    """
                    UPDATE leads
                    SET telegram_user_id = ?, updated_at = ?
                    WHERE id = ?
                      AND (telegram_user_id IS NULL OR (telegram_user_id BETWEEN 900000 AND 999999) OR telegram_user_id != ?)
                    """,
                    (ret_uid, now_ts, lead_id_val, ret_uid),
                )
            except sqlite3.IntegrityError:
                pass
        if ret_uname:
            conn.execute(
                "UPDATE leads SET username = ?, updated_at = ? WHERE id = ? AND (username IS NULL OR trim(username) = '' OR lower(username) != lower(?))",
                (ret_uname, now_ts, lead_id_val, ret_uname),
            )

    return cur_dlg

CAMPAIGN_STATUSES = ("draft", "running", "paused", "completed")
RECIPIENT_STATUSES = ("pending", "in_progress", "completed", "replied", "failed")

WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_RU = {
    "mon": "Пн",
    "tue": "Вт",
    "wed": "Ср",
    "thu": "Чт",
    "fri": "Пт",
    "sat": "Сб",
    "sun": "Вс",
}

DEFAULT_SCHEDULE_DAYS = {
    "mon": {"enabled": True, "start": "09:00", "end": "18:00"},
    "tue": {"enabled": True, "start": "09:00", "end": "18:00"},
    "wed": {"enabled": True, "start": "09:00", "end": "18:00"},
    "thu": {"enabled": True, "start": "09:00", "end": "18:00"},
    "fri": {"enabled": True, "start": "09:00", "end": "18:00"},
    "sat": {"enabled": False, "start": "10:00", "end": "16:00"},
    "sun": {"enabled": False, "start": "10:00", "end": "16:00"},
}

TARGET_CSV_FIELDS = (
    "username",
    "phone",
    "name",
    "company",
    "step1_text",
    "step2_text",
    "step3_text",
    "their_angle",
    "our_angle",
    "category",
    "audience",
    "website",
    "hook",
    "note",
    "telegram_user_id",
)

HEADER_ALIASES = {
    "username": "username",
    "user": "username",
    "tg": "username",
    "telegram": "username",
    "ник": "username",
    "юзернейм": "username",
    "контакт": "username",
    "contact": "username",
    "tg_link": "username",
    "ссылка": "username",
    "name": "name",
    "full_name": "name",
    "fullname": "name",
    "имя": "name",
    "фио": "name",
    "phone": "phone",
    "tel": "phone",
    "телефон": "phone",
    "номер": "phone",
    "whatsapp": "phone",
    "wa": "phone",
    "wa_phone": "phone",
    "company": "company",
    "org": "company",
    "компания": "company",
    "проект": "company",
    "название": "company",
    "сайт": "website",
    "website": "website",
    "url": "website",
    "домен": "website",
    "категория": "category",
    "category": "category",
    "ниша": "category",
    "niche": "category",
    "audience": "audience",
    "target_audience": "audience",
    "целевая аудитория": "audience",
    "целевая_аудитория": "audience",
    "ца": "audience",
    "их угол": "their_angle",
    "their_angle": "their_angle",
    "описание": "their_angle",
    "наш угол": "our_angle",
    "our_angle": "our_angle",
    "оффер": "our_angle",
    "хук": "hook",
    "hook": "hook",
    "первое касание": "step1_text",
    "first_touch": "step1_text",
    "шаг 1": "step1_text",
    "step1": "step1_text",
    "step1_text": "step1_text",
    "фоллоуап 1": "step2_text",
    "followup 1": "step2_text",
    "followup_1": "step2_text",
    "шаг 2": "step2_text",
    "step2": "step2_text",
    "step2_text": "step2_text",
    "фоллоуап 2": "step3_text",
    "followup 2": "step3_text",
    "followup_2": "step3_text",
    "шаг 3": "step3_text",
    "step3": "step3_text",
    "step3_text": "step3_text",
    "note": "note",
    "notes": "note",
    "comment": "note",
    "заметка": "note",
    "комментарий": "note",
    "telegram_user_id": "telegram_user_id",
    "tg_id": "telegram_user_id",
    "user_id": "telegram_user_id",
}


def _parse_account_ids(account_id=None, account_ids=None) -> list[int]:
    raw_list = []
    if isinstance(account_ids, str):
        try:
            parsed = json.loads(account_ids)
            if isinstance(parsed, list):
                raw_list.extend(parsed)
        except Exception:
            pass
    elif isinstance(account_ids, (list, tuple, set)):
        raw_list.extend(account_ids)
    if account_id is not None and not isinstance(account_id, bool):
        raw_list.append(account_id)
    out = []
    seen = set()
    for item in raw_list:
        if isinstance(item, bool) or item is None:
            continue
        try:
            val = int(item)
        except (TypeError, ValueError):
            continue
        if val > 0 and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _clean_handle(raw: str | None) -> str | None:
    cleaned = clean_tg_username(raw)
    return cleaned or None


def _clean_company_title(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s = re.sub(r"^\d+\.\s+", "", s).strip()
    return s or None


_LEGACY_CREATOROS_RE = re.compile(r"\bCreatorOS\b", re.IGNORECASE)
_FORBIDDEN_CREATOROS_RE = re.compile(r"(?:\bCreator\s*OS\b|creatoros)", re.IGNORECASE)
_LEGACY_STEP1_UPGRADE_RE = re.compile(
    r"(?:\bCreatorOS\b|If your user growth has hit a ceiling|plug-and-play growth arm|Want me to show how\s*$)",
    re.IGNORECASE,
)
_FOLLOWUP_STEP1_TOKENS = (
    "{followup_1}",
    "{followup_2}",
    "{step2_text}",
    "{step3_text}",
    "{фоллоуап 1}",
    "{фоллоуап_1}",
    "{фоллоуап 2}",
    "{фоллоуап_2}",
)
_FOLLOWUP_TEXT_RE = re.compile(
    r"(?:\bregarding\s+(?:my\s+)?last\s+message\b"
    r"|\byou['’]?re\s+doing\s+me\s+dirty\b"
    r"|\bdoing\s+me\s+dirty\b"
    r"|\bjust\s+bumping\b"
    r"|\bfollowing\s+up\s+(?:quickly\s+)?on\b"
    r"|\bchecking\s+(?:in|back)\s+on\b"
    r"|возвращаюсь\s+к\s+(?:письму|вопросу)"
    r"|пишу\s+финальный\s+раз"
    r"|\bstep\s*[23]\s+follow[\s-]?up\b)",
    re.IGNORECASE,
)


def _sanitize_legacy_brand(text: str | None) -> str:
    if not text:
        return ""
    return _LEGACY_CREATOROS_RE.sub("SoftUGC", str(text))


def _has_legacy_creatoros_brand(text: str | None) -> bool:
    return bool(text and _FORBIDDEN_CREATOROS_RE.search(str(text)))


def _is_followup_step1_violation(text: str | None) -> bool:
    if not text:
        return False
    raw = str(text)
    low = raw.lower()
    if any(tok in low for tok in _FOLLOWUP_STEP1_TOKENS):
        return True
    return bool(_FOLLOWUP_TEXT_RE.search(raw))


_LEGACY_BASE_MARKER_RE = re.compile(
    r"(?:legacy[_\s-]*1300|old[_\s-]*base|(?:^|[^0-9])1300(?:\+|[^0-9]|$)|старая\s+база|отработанная\s+база)",
    re.IGNORECASE,
)


def is_legacy_exhausted_recipient(
    rec: dict,
    *,
    step_idx: int = 0,
    campaign_name: str | None = None,
) -> bool:
    """Return True when recipient belongs to the old exhausted 1300+ base or is already touched."""
    extra = _extract_extra_fields(rec)
    fine_status = str(extra.get("fine_status") or "").strip().lower()
    if fine_status.startswith(("need_step", "seen_step", "legacy")) or fine_status in (
        "old_base",
        "old_base_1300",
        "exhausted",
    ):
        return True
    for key in (
        "source_base",
        "base",
        "batch",
        "segment",
        "lead_source",
        "source",
        "note",
        "lead_note",
        "description",
        "lead_description",
    ):
        val_extra = str(extra.get(key) or "").strip()
        val_rec = str(rec.get(key) or "").strip()
        if (val_extra and _LEGACY_BASE_MARKER_RE.search(val_extra)) or (
            val_rec and _LEGACY_BASE_MARKER_RE.search(val_rec)
        ):
            return True
    camp_label = str(campaign_name or rec.get("campaign_name") or "").strip()
    if camp_label and _LEGACY_BASE_MARKER_RE.search(camp_label):
        return True
    if step_idx == 0 and (rec.get("last_sent_at") or rec.get("sent_account_id")):
        return True
    return False


def _needs_legacy_vlad_step1_upgrade(text: str | None) -> bool:
    return bool(text and _LEGACY_STEP1_UPGRADE_RE.search(str(text)))


def _is_qa_campaign_name(name: str | None) -> bool:
    low = str(name or "").lower()
    return "[qa" in low or "qa тест" in low or "тест своих" in low


def _is_b2b_campaign_name(name: str | None) -> bool:
    return not any(k in str(name or "").lower() for k in ("ваканс", "vacanc"))


def _is_same_tg_identity(
    acc_raw: dict | None,
    clean_rec_uname: str,
    real_rec_peer_id: int | None,
) -> bool:
    if not acc_raw:
        return False
    acc_tid = acc_raw.get("telegram_user_id")
    if real_rec_peer_id is not None and acc_tid is not None:
        try:
            if int(acc_tid) == int(real_rec_peer_id):
                return True
        except (TypeError, ValueError):
            pass
    acc_u = (_clean_handle(acc_raw.get("telegram_username")) or "").lower()
    if clean_rec_uname and acc_u and acc_u == clean_rec_uname:
        return True
    return False


def _clean_step1_text(
    raw: str | None,
    company: str | None = None,
    *,
    is_b2b: bool = True,
) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    raw_str = str(raw).strip()
    if not raw_str:
        return None, None
    marker = "Actually, here's the rewrite based on what you gave me:"
    if marker in raw_str:
        raw_str = raw_str.split(marker, 1)[1].strip()
    low = raw_str.lower()
    if (
        low.startswith("i can't write this one")
        or low.startswith("i cannot write")
        or "didn't come through" in low
        or "prompt ends at" in low
        or "paste the outreach text" in low
        or "paste the original outreach text" in low
        or bool(re.fullmatch(r"(?:yc\s+[swf]\d{2}|hi,?|hey,?)", low))
    ):
        return None, "Пропущен: в CSV ошибка генерации текста (Cloudflare/пустое описание)"
    if is_b2b and _needs_legacy_vlad_step1_upgrade(raw_str):
        from leadgen.outreach_copy import upgrade_to_vlad_step1

        upgraded = upgrade_to_vlad_step1(raw_str, company=str(company or ""))
        return (upgraded.strip() or None), None
    text = _sanitize_legacy_brand(raw_str).strip()
    return (text or None), None


_OFFLINE_NON_ICP_RE = re.compile(
    r"(?:"
    r"архитектур\w*\s+(?:бюро|визуал|фасад|дизайн|и\s+дизайн)|ведущий\s+архитектор|"
    r"архитектор,\s*исследовател|архитекторы\.рф|арх\.рф|zaharov\s+architect|abd\s+architects|"
    r"archbutik|archivibe|archblago|karst\.studio|architectural\s+(?:bureau|visualization)|"
    r"3d\s+renderings\s+of\s+residential|благоустройств|застройщик|жилых\s+комплекс|новостро|"
    r"брокер\s+по\s+недвижимост|клуб\s+недвижимост|недвижимый\s+подкаст|"
    r"федеральный\s+девелопер|школа\s+девелопера|девелоперы\.рф|девелоперских\s+проектов|"
    r"девелопер\s+создаю|девелопмент\s+и\s+маркетинг|девелопмент\s+на\s+карте|"
    r"городской\s+ландшафт|территор\w*\s+и\s+проект|маркетолог\s+пространств|"
    r"городской\s+среды|общественных\s+пространств|земельных\s+участков|квадратного\s+метра|"
    r"диалоги\s+о\s+городе|проектирую\s+красивые\s+дома|urban\s+mobility|"
    r"дизайн[а-я]*\s+(?:интерьер|ресторан)|дизайн-бюро|текстильн\w*\s+дизайн|decor\s+bonjour|"
    r"механизац\w*\s+декор|стеклофибробетон|квартирный\s+ответ|"
    r"детск\w*\s+(?:уличн|игров|площад|и\s+спортивн)|igratex|silver-town|"
    r"уличн\w*\s+мебел|беседк\w*\s+из|клееного\s+бруса|мебел\w*\s+для\s+ресторан|"
    r"[cс]троительств\w*\s+бассейн|simple-pools|люки\s+и\s+двери|индустриальн\w*\s+парк|"
    r"площадк\w*\s+для\s+собак|жизни\s+с\s+собаками|"
    r"производств\w*\s+брюк|джинс|косметическ\w*\s+бренд|feelnature|эфирн\w*\s+масл|"
    r"психолог|нумеролог|психосоматик|гештальт|бизнес-коуч|аудит\s+коммуникации|"
    r"экскурси|проводник.*пхукет|phuket.*проводник|передержк\w*.*животн|выгул|"
    r"певиц|вокал|говорить\s+или\s+петь|сонграйтинг|музыкальн\w*\s+(?:лейбл|издательств)|"
    r"звукорежиссер|музыка\s+для\s+кино|слушай\s+мои\s+песни|трэк\s+|концерт\w*,\s+спектакл|"
    r"площадок\s+под\s+концерт|медиа\s+о\s+концерт|услуг\w*\s+для\s+артистов|артистов\s+слушали|"
    r"kassy\.ru|организатор\s+мероприятий|elenaetlesgarcons|erphymusic|"
    r"аренда\s+звука|открытые\s+микрофон|dance\s+school|аудиокнига\s+о\s+смысле|"
    r"бухгалтерск\w*\s+компани|бухгалтер\s+пр|налогов\w*\s+помощь|"
    r"внедрени\w*\s+1[cс]|менеджер\s+1[cс]|вокруг\s+1[cс]|"
    r"торговое\s+оборудован|подбор\w*\s+кадр|профессия\s+hr|обучение\s+тм\s+в|"
    r"огэ/егэ|школа\s+искусств|научн\w*\s+клуб|филантропи|общественн\w*\s+деятел|"
    r"вселенной\s+«хронограф»|маркетинг\s*-\s*в\s+бан|"
    r"скачать\s+с\s+яндекс|404\s+ошибка|заблокирован\s+хостинг|"
    r"служб\w*\s+поддержк|техника\s+по\s+выгодным\s+ценам|ивент-агентств\w*\s+с\s+барной|"
    r"co-owner\s+@mol_bar|залов\s+для\s+тренировок|здоровье\s+без\s+аптек|"
    r"i\s+can['’]?t\s+write\s+this\s+one|cloudflare\s+anti-bot\s+interstitial|"
    r"tgcenterapp\.ru|1024ai\.ru|bugbounty\.bi\.zone/profile/|"
    r"запуск\w*\s+контент-завод|усиливать\s+бренд\s+через\s+видеоконтент"
    r")",
    re.I,
)

_OFFLINE_JUNK_USERNAMES = frozenset(
    {
        "valentinsko", "stnslvlbnv", "igorgorbulev", "khasan_ow", "dimosbarbos",
        "skewer74", "radovssky", "katya_volkova16", "damelkin", "zyuk05",
        "valery_leon", "chereshnevaya_masha", "financial_designer", "uncle_kekos",
        "yuliya_yukhta", "super_taco", "jwmw85", "abiiii0707", "vkrupnov",
        "ofmninja", "praamzius", "bychef", "itrecruit", "khibinite",
        "tgsoft_oleg", "tgsoft_roman", "chatgpt985", "pusik34", "igornaumov_ai", "frixeee",
    }
)


def _fix_mojibake(s: str | None) -> str:
    txt = str(s or "")
    if "Ð" in txt or "Ñ" in txt:
        try:
            return txt.encode("latin1").decode("utf-8")
        except Exception:
            return txt
    return txt


def is_offline_non_icp_contact(
    *,
    username: str | None = None,
    name: str | None = None,
    company: str | None = None,
    website: str | None = None,
    their_angle: str | None = None,
) -> bool:
    uname = (username or "").strip().lstrip("@").lower()
    if uname in _OFFLINE_JUNK_USERNAMES or (uname and uname.endswith("bot")):
        return True
    angle_fixed = _fix_mojibake(their_angle)
    blob = " ".join(
        part for part in (_fix_mojibake(name), _fix_mojibake(company), str(website or ""), angle_fixed) if part
    )
    if _OFFLINE_NON_ICP_RE.search(blob):
        return True
    return False


_NO_PRODUCT_MARKER_RE = re.compile(
    r"(?:недостаточно\s+информации(?:\s+о\s+продукте)?|нет\s+информации\s+о\s+продукте|"
    r"пустой\s+продукт|описание\s+продукта\s+отсутствует|"
    r"i\s+can['’]?t\s+write\s+this\s+one|i\s+cannot\s+write|cloudflare\s+anti-bot)",
    re.IGNORECASE,
)
_LAST_MILE_NON_ICP_ROLE_RE = re.compile(
    r"(?:\bugc[\s\-]*creator\b|ugc[\s\-]*креатор|\bvideo\s+creator\b|\bfreelancer\b|фрилансер|"
    r"\bweb3\s+shiller\b|\bcrypto\s+shiller\b|\bshiller\b|@?matrixreach_bot\b)",
    re.IGNORECASE,
)
_BROKEN_STEP1_STUB_RE = re.compile(
    r"^(?:hi[,!.?]*|hey[,!.?]*|hello[,!.?]*|yc\s+[swf]\d{2}|test)$",
    re.IGNORECASE,
)


_VACANCY_CAMPAIGN_NAME_RE = re.compile(
    r"(?:ваканс|vacanc|отклик\w*\s+на\s+ваканс|tg[\s_-]*jobs?\b)",
    re.IGNORECASE,
)
_VACANCY_PROTECTED_USERNAMES = frozenset({"vladwilhelm"})
_VACANCY_PROTECTED_NAMES = frozenset({"vladislav wilhelm"})
VACANCY_MAX_STEP1_AGE_HOURS: float = 72.0
_VACANCY_JUNK_ROLE_RE = re.compile(
    r"(?:стори[сз][\s_-]*мейкер|story[\s_-]*mak|(?:оформлени|ведени|монтаж)\w*\s+стори[сз]|"
    r"иллюстра(?:тор|ц)\w*[\s\S]{0,80}детск\w*\s+книг|"
    r"(?:монтаж|нарезк|рилсмейкер)\w*[\s\S]{0,35}\bмем(?:ов|ы|ами|ам)?\b)",
    re.IGNORECASE,
)


def is_vacancy_campaign_name(name: str | None) -> bool:
    return bool(name and _VACANCY_CAMPAIGN_NAME_RE.search(str(name)))


BLOCKED_OUTREACH_HEALTHS: frozenset[str] = frozenset(
    {"frozen", "banned", "restricted", "unauthorized"}
)

_CYRILLIC_CHAR_RE = re.compile(r"[\u0400-\u04FF]")
_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
_INLINE_NON_PROSE_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|t\.me/\S+|(?<!\w)@[A-Za-z0-9_]{2,}|\b[\w.+-]+@[\w-]+\.[\w.-]+\b|\{[^{}]+\}|\b\d+(?:[.,]\d+)?[kKmM%xх]*\b)",
    re.IGNORECASE,
)
_INLINE_NEUTRAL_BRAND_RE = re.compile(
    r"\b(?:softugc|ai|ugc|ofm|tg|wa|ru|en|ar|b2b|saas|d2c|ecom|e-com|crm|api|sdk|cpm|cpa|roi|ltv|ctr|kpi|hr|ceo|cmo|bd|ua|pr|smm|seo|kol|web3|defi|revshare|reels|shorts|tiktok|snapchat|instagram|youtube|telegram|whatsapp|linkedin|upwork|kwork|profi|manychat|heygen|kling|seedance|omni|elevenlabs|higgsfield|faceless|whop|meta|shopify|salla|zid|airtable|stripe|founder|hh|gcc|mena|ksa|uae)\b",
    re.IGNORECASE,
)

try:
    from leadgen.language_router import (
        assert_copy_matches_language as _router_assert_copy_matches_language,
    )
except ImportError:  # pragma: no cover
    _router_assert_copy_matches_language = None


_CYRILLIC_WORD_RE = re.compile(r"[А-Яа-яЁё]+")
_ALPHA_CHAR_RE = re.compile(r"[A-Za-zА-Яа-яЁё\u0600-\u06FF]")
_EN_DISALLOWED_CYRILLIC_WORDS: frozenset[str] = frozenset(
    {
        "привет",
        "здравствуйте",
        "добрый",
        "доброе",
        "спасибо",
        "пока",
        "мы",
        "наш",
        "смотри",
        "смотрите",
        "подскажите",
        "хотите",
        "можем",
        "актуально",
        "интересно",
        "коллеги",
        "ребята",
        "друзья",
        "давай",
        "давайте",
    }
)


def _inline_assert_copy_matches_language(
    text: str,
    expected_language: str,
    *,
    allow_cyrillic_name: bool = True,
) -> tuple[bool, str]:
    lang = str(expected_language or "").strip().lower()
    if lang not in ("ru", "en", "ar"):
        return False, f"Unsupported expected_language: {expected_language!r}"
    raw = str(text or "").strip()
    if not raw:
        return False, "Outreach copy text is empty"
    if lang == "ar":
        prose = _INLINE_NEUTRAL_BRAND_RE.sub(" ", _INLINE_NON_PROSE_RE.sub(" ", raw))
        if _CYRILLIC_CHAR_RE.search(prose):
            return False, "AR campaign copy must not contain Cyrillic text"
        ar_count = len(_ARABIC_CHAR_RE.findall(prose))
        if ar_count < 4:
            return False, "AR campaign copy must contain Arabic text"
        lat_count = len(_LATIN_CHAR_RE.findall(prose))
        ar_ratio = ar_count / (ar_count + lat_count)
        if ar_ratio < 0.35:
            return (
                False,
                f"AR campaign copy has predominantly non-Arabic text ({ar_ratio:.0%} Arabic)",
            )
        return True, ""
    if lang == "en":
        prose = _INLINE_NON_PROSE_RE.sub(" ", raw)
        cyr_words = _CYRILLIC_WORD_RE.findall(prose)
        cyr_count = sum(len(w) for w in cyr_words)
        lat_count = len(_LATIN_CHAR_RE.findall(prose))
        if lat_count < 2:
            if cyr_count > 0:
                return False, "EN campaign copy must not be Russian text"
            return False, "EN campaign copy lacks English prose"
        if cyr_words:
            if not allow_cyrillic_name:
                return False, "EN campaign template must not contain Cyrillic text"
            if len(cyr_words) >= 2:
                return False, "EN campaign copy contains multi-word Cyrillic text"
            single_word = cyr_words[0]
            if (
                not single_word[0].isupper()
                or single_word.casefold() in _EN_DISALLOWED_CYRILLIC_WORDS
                or not re.search(
                    rf"\b(?:Hey|Hi|Hello|Dear)[,\s]+{re.escape(single_word)}\b",
                    prose,
                )
            ):
                return False, "EN campaign copy contains unexpected Cyrillic word"
        return True, ""
    prose = _INLINE_NEUTRAL_BRAND_RE.sub(" ", _INLINE_NON_PROSE_RE.sub(" ", raw))
    cyr_count = len(_CYRILLIC_CHAR_RE.findall(prose))
    if cyr_count < 2:
        return False, "RU campaign copy must contain Cyrillic text"
    lat_count = len(_LATIN_CHAR_RE.findall(prose))
    cyr_ratio = cyr_count / (cyr_count + lat_count)
    if cyr_ratio < 0.35:
        return (
            False,
            f"RU campaign copy has predominantly non-Cyrillic text ({cyr_ratio:.0%} Cyrillic)",
        )
    return True, ""


def assert_campaign_copy_language(
    text: str,
    expected_language: str | None,
    *,
    allow_cyrillic_name: bool = True,
) -> tuple[bool, str]:
    """Validate outreach copy against campaign.language ('ru', 'en', or 'ar')."""
    raw_lang = str(expected_language or "").strip().lower()
    if not raw_lang:
        return True, ""
    if raw_lang in ("ru", "rus", "russian") or raw_lang.startswith(("ru-", "ru_")):
        lang = "ru"
    elif raw_lang in ("ar", "ara", "arabic") or raw_lang.startswith(("ar-", "ar_")):
        lang = "ar"
    elif raw_lang in ("en", "eng", "english") or raw_lang.startswith(("en-", "en_")):
        lang = "en"
    else:
        lang = raw_lang
    if _router_assert_copy_matches_language is not None:
        try:
            return _router_assert_copy_matches_language(
                text, lang, allow_cyrillic_name=allow_cyrillic_name  # type: ignore[arg-type,call-arg]
            )
        except TypeError:
            ok, reason = _router_assert_copy_matches_language(text, lang)  # type: ignore[arg-type]
            if ok and not allow_cyrillic_name and lang == "en":
                prose = _INLINE_NON_PROSE_RE.sub(" ", str(text or ""))
                if _CYRILLIC_WORD_RE.search(prose):
                    return False, "EN campaign template must not contain Cyrillic text"
            return ok, reason
    return _inline_assert_copy_matches_language(text, lang, allow_cyrillic_name=allow_cyrillic_name)


def _has_non_placeholder_template_prose(text: str | None) -> bool:
    """Return True when a campaign template contains actual prose beyond URLs, handles, and {placeholders}."""
    stripped = _INLINE_NON_PROSE_RE.sub(" ", str(text or ""))
    return len(_ALPHA_CHAR_RE.findall(stripped)) >= 2


def _coerce_outreach_daily_limit(raw_val: Any, default: int = 20) -> int:
    if raw_val is None:
        return default
    try:
        return max(0, int(raw_val))
    except (TypeError, ValueError):
        return default


_OUTREACH_DB_LOCKS_GUARD = threading.Lock()
_OUTREACH_DB_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _db_concurrency_key(conn) -> str:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for r in rows:
            if str(r[1] or "") == "main":
                fpath = str(r[2] or "").strip()
                if fpath:
                    return os.path.abspath(fpath)
    except Exception as exc:
        logger.debug("PRAGMA database_list fallback in _db_concurrency_key: %s", exc)
    return f"conn:{id(conn)}"


def get_db_outreach_lock(conn) -> asyncio.Lock:
    """Return a loop-scoped asyncio.Lock serializing concurrent live outreach runs per DB."""
    loop = asyncio.get_running_loop()
    key = (id(loop), _db_concurrency_key(conn))
    with _OUTREACH_DB_LOCKS_GUARD:
        stale = [k for k in _OUTREACH_DB_LOCKS if k[0] != id(loop) and len(_OUTREACH_DB_LOCKS) > 32]
        for sk in stale:
            _OUTREACH_DB_LOCKS.pop(sk, None)
        lock = _OUTREACH_DB_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _OUTREACH_DB_LOCKS[key] = lock
        return lock


def _validate_recipient_copy_language(
    rendered_text: str,
    camp_lang: str,
    rec: Mapping[str, Any] | dict | None = None,
) -> tuple[bool, str]:
    """Validate rendered recipient text while never falsely rejecting interpolated {name} script."""
    ok, reason = assert_campaign_copy_language(rendered_text, camp_lang)
    if ok or not isinstance(rec, Mapping):
        return ok, reason
    raw = str(rendered_text or "").strip()
    raw_name = str(rec.get("name") or "").strip()
    if not raw or not raw_name:
        return ok, reason
    candidates = [raw_name]
    first_tok = raw_name.split()[0]
    if first_tok and first_tok != raw_name:
        candidates.append(first_tok)
    cleaned = raw
    for tok in sorted(set(candidates), key=len, reverse=True):
        if tok and tok != cleaned:
            cleaned = cleaned.replace(tok, " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.!?;:-")
    if len(_LATIN_CHAR_RE.findall(cleaned)) + len(_CYRILLIC_CHAR_RE.findall(cleaned)) + len(_ARABIC_CHAR_RE.findall(cleaned)) < 2:
        return ok, reason
    if cleaned != raw:
        ok2, reason2 = assert_campaign_copy_language(cleaned, camp_lang)
        if ok2:
            return True, ""
        return ok2, reason2
    return ok, reason


def is_account_eligible_for_outreach(
    acc_raw: Mapping[str, Any] | dict | None,
    *,
    allow_spambot_warm: bool = False,
) -> tuple[bool, str]:
    """Return (eligible, reason) enforcing status=='connected' and anti-ban health blocks."""
    if not acc_raw:
        return False, "missing_account"
    status_val = str(acc_raw.get("status") or "").strip().lower()
    if status_val != "connected":
        return False, f"status_{status_val or 'unknown'}"
    health_val = str(acc_raw.get("health") or "active").strip().lower()
    if health_val in ("banned", "restricted", "unauthorized"):
        return False, f"health_{health_val}"
    if health_val == "frozen":
        if allow_spambot_warm and _is_spambot_restriction_error(acc_raw.get("last_error")):
            return True, "spambot_warm_only"
        return False, "health_frozen"
    return True, "active"


def get_account_global_sent_today(
    conn,
    account_id: int,
    *,
    acc_raw: dict | None = None,
    today: str | None = None,
) -> int:
    """Return global sent_today for an account across all campaigns."""
    eff_today = (today or "").strip() or utc_today()
    row = acc_raw
    if row is None:
        try:
            row = load_account(conn, int(account_id))
        except LookupError:
            return 0
    acc_sent = 0
    try:
        acc_pub = public_account(dict(row))
        acc_sent = int(acc_pub.get("sent_today") or 0)
    except Exception as exc:
        logger.debug("public_account fallback in get_account_global_sent_today: %s", exc)
        if str(row.get("sent_date") or "") == eff_today:
            acc_sent = int(row.get("sent_today") or 0)
    if str(row.get("sent_date") or "") == eff_today:
        acc_sent = max(acc_sent, int(row.get("sent_today") or 0))
    cr_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM campaign_recipients
        WHERE sent_account_id = ?
          AND substr(COALESCE(last_sent_at, ''), 1, 10) = ?
          AND COALESCE(current_step, 0) >= 1
        """,
        (int(account_id), eff_today),
    ).fetchone()
    cr_sent = int(cr_row["cnt"] or 0) if cr_row is not None else 0
    return max(acc_sent, cr_sent)


def _reserve_account_send_slot(
    conn,
    account_id: int,
    *,
    allow_spambot_warm: bool,
    today_iso: str,
) -> tuple[bool, dict | None, int, int]:
    """Atomically verify eligibility + global cap and reserve 1 send slot under locked_conn."""
    with locked_conn(conn):
        try:
            live_acc = load_account(conn, int(account_id))
        except LookupError:
            return False, None, 0, 0
        eligible, _reason = is_account_eligible_for_outreach(
            live_acc, allow_spambot_warm=allow_spambot_warm
        )
        daily_lim = _coerce_outreach_daily_limit(live_acc.get("daily_limit"), 20)
        global_sent = get_account_global_sent_today(
            conn, int(account_id), acc_raw=live_acc, today=today_iso
        )
        if not eligible or global_sent >= daily_lim:
            return False, live_acc, daily_lim, global_sent
        new_sent = global_sent + 1
        conn.execute(
            """
            UPDATE accounts
            SET sent_today = ?, sent_date = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_sent, today_iso, utc_now(), int(account_id)),
        )
        conn.commit()
        live_acc["sent_today"] = new_sent
        live_acc["sent_date"] = today_iso
        return True, live_acc, daily_lim, new_sent


def _release_account_send_slot(
    conn,
    account_id: int,
    *,
    today_iso: str,
) -> None:
    """Release a reserved global daily send slot if the actual send aborted before delivery."""
    with locked_conn(conn):
        row = conn.execute(
            "SELECT sent_today, sent_date FROM accounts WHERE id = ?",
            (int(account_id),),
        ).fetchone()
        if row is None:
            return
        if str(row["sent_date"] or "") == today_iso:
            cur_val = int(row["sent_today"] or 0)
            new_val = max(0, cur_val - 1)
            conn.execute(
                "UPDATE accounts SET sent_today = ?, updated_at = ? WHERE id = ?",
                (new_val, utc_now(), int(account_id)),
            )
            conn.commit()


def _iter_custom_template_step_texts(parsed: Mapping[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    step_keys = {"1", "2", "3", "step1", "step2", "step3", "step_1", "step_2", "step_3"}
    for raw_k, raw_v in parsed.items():
        k_norm = str(raw_k or "").strip().lower()
        if k_norm not in step_keys:
            continue
        if isinstance(raw_v, str) and raw_v.strip():
            out.append((str(raw_k), raw_v.strip()))
        elif isinstance(raw_v, Mapping):
            txt = str(raw_v.get("template_text") or raw_v.get("text") or "").strip()
            if txt:
                out.append((str(raw_k), txt))
    return out


def _validate_template_text_language(
    text: str | None,
    expected_language: str | None,
    *,
    label: str = "шаблон",
) -> str | None:
    lang = str(expected_language or "").strip().lower()
    if lang not in ("ru", "en", "ar"):
        return None
    raw = str(text or "").strip()
    if not raw or not _has_non_placeholder_template_prose(raw):
        return None
    ok, reason = assert_campaign_copy_language(raw, lang, allow_cyrillic_name=False)
    if ok:
        return None
    return f"Несоответствие языка кампании ({lang}) в {label}: {reason}"


def is_ru_expert_campaign(camp: Mapping[str, Any] | dict | None, name_override: str | None = None) -> bool:
    """Return True when campaign targets the isolated RU Experts segment."""
    if isinstance(camp, Mapping):
        seg = str(camp.get("segment") or "").strip().lower()
        cp = str(camp.get("copy_profile") or "").strip().lower()
        if seg == "ru_expert" or cp == "ru_expert":
            return True
    cname = str(
        name_override
        if name_override is not None
        else (camp.get("name") if isinstance(camp, Mapping) else "")
        or ""
    ).strip().lower()
    return "рф-эксперт" in cname or "ru_expert" in cname or "ru expert" in cname


def _table_columns_set(conn, table_name: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(r[1]) for r in rows}
    except sqlite3.Error as exc:
        logger.debug("Failed to inspect table %s: %s", table_name, exc)
        return set()


def is_whatsapp_campaign(
    camp: Mapping[str, Any] | dict | None,
    *,
    provider_hint: str | None = None,
) -> bool:
    """Return True if campaign or its account pool uses WhatsApp."""
    if provider_hint and str(provider_hint).strip().lower() in ("whatsapp", "wa"):
        return True
    if not isinstance(camp, Mapping):
        return False
    prov_val = str(camp.get("provider") or "").strip().lower()
    if prov_val in ("whatsapp", "wa"):
        return True
    accounts_list = camp.get("accounts")
    if isinstance(accounts_list, list) and accounts_list:
        provs = {str(a.get("provider") or "telegram").strip().lower() for a in accounts_list if isinstance(a, Mapping)}
        if provs == {"whatsapp"}:
            return True
    cname = str(camp.get("name") or "").strip().lower()
    return "(wa)" in cname or "whatsapp" in cname or "— wa" in cname or " - wa" in cname


def _whale_icp_guard_reason(
    rec: Mapping[str, Any] | dict,
    camp: Mapping[str, Any] | dict | None = None,
) -> str:
    """Enforce Whale-only ICP rejections strictly when camp or lead segment is 'whale'."""
    camp_seg = str((camp or {}).get("segment") or "").strip().lower()
    rec_seg = str(rec.get("lead_segment") or rec.get("segment") or "").strip().lower()
    if camp_seg != "whale" and rec_seg != "whale":
        return ""
    try:
        from leadgen.supply_side import whale_icp_reject_reason
    except ImportError:
        return ""
    niche_val = str(rec.get("category") or rec.get("lead_niche") or "").strip()
    note_val = f"{rec.get('their_angle') or ''}\n{rec.get('note') or ''}\n{rec.get('lead_note') or ''}".strip()
    desc_val = str(rec.get("lead_description") or "").strip()
    payload = {
        "name": str(rec.get("name") or ""),
        "company": str(rec.get("company") or ""),
        "project": str(rec.get("company") or ""),
        "category": niche_val,
        "niche": niche_val,
        "note": note_val,
        "description": desc_val,
        "their_angle": desc_val or note_val,
        "url": str(rec.get("website") or rec.get("lead_url") or ""),
        "lead_source": str(rec.get("lead_source") or ""),
        "segment": "whale",
    }
    return str(whale_icp_reject_reason(payload, category=niche_val or None) or "").strip()


def is_vacancy_campaign(camp: dict | None, name_override: str | None = None) -> bool:
    camp_name = str(
        name_override
        if name_override is not None
        else ((camp or {}).get("name") or "")
    )
    if is_vacancy_campaign_name(camp_name):
        return True
    if not isinstance(camp, dict):
        return False
    raw_sources = camp.get("leadgen_sources")
    if isinstance(raw_sources, list) and any(
        str(s or "").strip().lower().startswith("vacancies") for s in raw_sources
    ):
        return True
    raw_json = str(camp.get("leadgen_sources_json") or "")
    if '"vacancies' in raw_json.lower():
        return True
    return False


def is_ofm_campaign(camp: dict | None, name_override: str | None = None) -> bool:
    from app.hygiene import is_ofm_campaign_name

    camp_name = str(
        name_override
        if name_override is not None
        else ((camp or {}).get("name") or "")
    )
    raw_sources = (camp or {}).get("leadgen_sources") if isinstance(camp, dict) else None
    src_json = (
        json.dumps(raw_sources, ensure_ascii=False)
        if isinstance(raw_sources, list)
        else ((camp or {}).get("leadgen_sources_json") if isinstance(camp, dict) else None)
    )
    return is_ofm_campaign_name(camp_name, src_json)


def find_vacancy_account_pool_violations(
    conn,
    campaign_id: int | None,
    camp: dict | None = None,
) -> list[dict]:
    target_camp = (
        camp
        if isinstance(camp, dict)
        else (get_campaign(conn, int(campaign_id)) if campaign_id is not None else {})
    )
    if not is_vacancy_campaign(target_camp):
        return []

    acc_ids = _parse_account_ids(
        target_camp.get("account_id"),
        target_camp.get("account_ids") or target_camp.get("account_ids_json"),
    )
    if not acc_ids:
        return []

    violations: list[dict] = []
    placeholders = ",".join("?" for _ in acc_ids)
    acc_rows = conn.execute(
        f"SELECT id, telegram_username, telegram_name, phone FROM accounts WHERE id IN ({placeholders})",
        tuple(acc_ids),
    ).fetchall()
    acc_by_id = {int(r["id"]): as_dict(r) for r in acc_rows}

    for aid in acc_ids:
        acc_obj = acc_by_id.get(int(aid)) or {}
        uname_low = (_clean_handle(acc_obj.get("telegram_username")) or "").lower()
        tname_low = str(acc_obj.get("telegram_name") or "").strip().lower()
        if uname_low in _VACANCY_PROTECTED_USERNAMES or tname_low in _VACANCY_PROTECTED_NAMES:
            label = f"@{uname_low}" if uname_low else (acc_obj.get("telegram_name") or f"#{aid}")
            violations.append(
                {
                    "code": "vacancy_on_protected_account",
                    "account_id": int(aid),
                    "message": (
                        f"Рассылка по вакансиям жёстко запрещена с защищённого аккаунта "
                        f"{label} (#{aid}, vladwilhelm): используйте только отдельный выделенный аккаунт"
                    ),
                }
            )

    cid_val = int(campaign_id) if campaign_id is not None else -1
    other_camps = conn.execute(
        "SELECT * FROM campaigns WHERE id != ?",
        (cid_val,),
    ).fetchall()
    b2b_owners_by_acc: dict[int, list[str]] = {}
    b2b_camp_ids: list[int] = []
    for oc in other_camps:
        oc_dict = as_dict(oc)
        oc_name = str(oc_dict.get("name") or "")
        if is_vacancy_campaign(oc_dict) or is_ru_expert_campaign(oc_dict) or _is_qa_campaign_name(oc_name):
            continue
        b2b_camp_ids.append(int(oc_dict["id"]))
        oc_acc_ids = _parse_account_ids(oc_dict.get("account_id"), oc_dict.get("account_ids_json"))
        for baid in oc_acc_ids:
            b2b_owners_by_acc.setdefault(int(baid), []).append(oc_name)

    if b2b_camp_ids:
        ph_b2b = ",".join("?" for _ in b2b_camp_ids)
        used_rows = conn.execute(
            f"""
            SELECT DISTINCT cr.sent_account_id, cr.assigned_account_id, c.name AS camp_name
            FROM campaign_recipients cr
            JOIN campaigns c ON c.id = cr.campaign_id
            WHERE cr.campaign_id IN ({ph_b2b})
              AND (cr.sent_account_id IS NOT NULL OR cr.assigned_account_id IS NOT NULL)
            """,
            tuple(b2b_camp_ids),
        ).fetchall()
        for ur in used_rows:
            cname = str(ur["camp_name"] or "B2B")
            for col in ("sent_account_id", "assigned_account_id"):
                if ur[col] is not None:
                    baid = int(ur[col])
                    if cname not in b2b_owners_by_acc.setdefault(baid, []):
                        b2b_owners_by_acc[baid].append(cname)

    for aid in acc_ids:
        shared_camps = b2b_owners_by_acc.get(int(aid))
        if shared_camps:
            acc_obj = acc_by_id.get(int(aid)) or {}
            uname_label = _clean_handle(acc_obj.get("telegram_username"))
            acc_tag = f"@{uname_label} (#{aid})" if uname_label else f"#{aid}"
            violations.append(
                {
                    "code": "vacancy_shares_b2b_account_pool",
                    "account_id": int(aid),
                    "message": (
                        f"Рассылка по вакансиям не может использовать B2B-пул аккаунтов "
                        f"({acc_tag} уже привязан к B2B-кампании «{shared_camps[0]}»): "
                        f"разрешён только отдельный выделенный аккаунт под вакансии"
                    ),
                }
            )
    return violations


def _earliest_recipient_dt(rec: dict) -> tuple[datetime | None, str | None]:
    candidates: list[tuple[datetime, str]] = []
    for key in ("lead_created_at", "created_at"):
        raw = rec.get(key)
        dt_val = _parse_iso_dt(raw)
        if dt_val is not None:
            candidates.append((dt_val, str(raw)))
    if not candidates:
        return None, None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0]


def _is_stale_vacancy_step1(
    rec: dict,
    *,
    step_idx: int,
    camp: dict | None = None,
    campaign_name: str | None = None,
    now_dt: datetime | None = None,
) -> bool:
    if step_idx != 0:
        return False
    cname = str(campaign_name if campaign_name is not None else ((camp or {}).get("name") or ""))
    if not is_vacancy_campaign(camp, name_override=cname) or _is_qa_campaign_name(cname):
        return False
    created_dt, _ = _earliest_recipient_dt(rec)
    if created_dt is None:
        return False
    ref_dt = now_dt if isinstance(now_dt, datetime) else datetime.now(timezone.utc)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
    age_hours = (ref_dt - created_dt).total_seconds() / 3600.0
    return age_hours > VACANCY_MAX_STEP1_AGE_HOURS


def has_last_mile_icp_defect(
    rec: dict,
    *,
    step_idx: int,
    rendered_text: str,
    step: dict,
    steps: list[dict],
    is_qa_camp: bool = False,
    campaign_name: str | None = None,
    camp: dict | None = None,
) -> bool:
    clean_uname = (_clean_handle(rec.get("username")) or "").lower()
    if clean_uname and (clean_uname == "matrixreach_bot" or clean_uname.endswith("bot")):
        return True

    is_vacancy_camp = is_vacancy_campaign(camp, name_override=campaign_name)
    is_ofm_camp = is_ofm_campaign(camp, name_override=campaign_name)

    text_fields = (
        (
            rec.get("step1_text"),
            rec.get("our_angle"),
        )
        if is_ofm_camp
        else (
            rec.get("note"),
            rec.get("category"),
            rec.get("their_angle"),
            rec.get("our_angle"),
            rec.get("step1_text"),
            rec.get("lead_note"),
            rec.get("lead_description"),
        )
    )
    for field_val in text_fields:
        fixed = _fix_mojibake(field_val)
        if fixed and _NO_PRODUCT_MARKER_RE.search(fixed):
            return True

    profile_blob = " ".join(
        _fix_mojibake(val)
        for val in (
            rec.get("username"),
            rec.get("name"),
            rec.get("company"),
            rec.get("category"),
            rec.get("note"),
            rec.get("their_angle"),
            rec.get("lead_note"),
            rec.get("lead_description"),
        )
        if val
    )
    if is_vacancy_camp:
        vac_blob = f"{profile_blob} {_fix_mojibake(rendered_text)}"
        if _VACANCY_JUNK_ROLE_RE.search(vac_blob):
            return True
    if not is_vacancy_camp and not is_ofm_camp and profile_blob and _LAST_MILE_NON_ICP_ROLE_RE.search(profile_blob):
        return True
    if not is_qa_camp:
        from app.hygiene import _has_messenger_contact, sniper_lead_violation_reason

        if not _has_messenger_contact(
            username=rec.get("username"),
            phone=rec.get("phone"),
            telegram_user_id=rec.get("telegram_user_id"),
        ):
            return True
        eff_icp_segment = str(
            (camp or {}).get("segment") or rec.get("lead_segment") or rec.get("segment") or ""
        ).strip().lower()
        if sniper_lead_violation_reason(
            name=str(rec.get("name") or ""),
            company=str(rec.get("company") or ""),
            niche=str(rec.get("category") or rec.get("lead_niche") or ""),
            note=f"{rec.get('their_angle') or ''}\n{rec.get('note') or ''}\n{rec.get('lead_note') or ''}".strip(),
            description=str(rec.get("lead_description") or ""),
            url=str(rec.get("website") or rec.get("lead_url") or ""),
            lead_source=str(rec.get("lead_source") or ""),
            vacancies_enabled=is_vacancy_camp,
            ofm_enabled=is_ofm_camp,
            segment=eff_icp_segment,
        ):
            return True
        if _whale_icp_guard_reason(rec, camp):
            return True
    if not is_qa_camp and not is_ofm_camp and is_offline_non_icp_contact(
        username=clean_uname,
        name=rec.get("name"),
        company=rec.get("company"),
        website=rec.get("website"),
        their_angle=rec.get("their_angle") or rec.get("note"),
    ):
        return True

    rec_s1 = str(rec.get("step1_text") or "").strip()
    if rec_s1 and _BROKEN_STEP1_STUB_RE.fullmatch(rec_s1):
        return True

    s0_tmpl = str(
        (steps[0].get("template_text") if steps else step.get("template_text")) or ""
    ).lower()
    uses_step1_var = any(
        tok in s0_tmpl
        for tok in ("{step1_text}", "{first_touch}", "{первое касание}", "{первое_касание}")
    )

    if step_idx == 0:
        clean_rendered = rendered_text.strip()
        has_img = bool((step.get("image_url") or "").strip())
        if not clean_rendered and not has_img:
            return True
        if clean_rendered and _BROKEN_STEP1_STUB_RE.fullmatch(clean_rendered):
            return True
        if not is_qa_camp and (uses_step1_var or rec_s1) and len(clean_rendered) < 25:
            return True
    else:
        if not is_qa_camp and rec_s1 and len(rec_s1) < 25:
            return True

    return False


def _extract_extra_fields(recipient: dict) -> dict[str, str]:
    for dict_key in ("extra_fields", "custom_vars"):
        raw_extra = recipient.get(dict_key)
        if isinstance(raw_extra, dict):
            return {str(k): str(v or "") for k, v in raw_extra.items() if str(k).strip()}
    for json_key in ("extra_json", "custom_vars_json"):
        raw_json = recipient.get(json_key)
        if raw_json and isinstance(raw_json, str):
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    return {str(k): str(v or "") for k, v in parsed.items() if str(k).strip()}
            except Exception:
                pass
    return {}


_SPINTAX_INNER_RE = re.compile(r"\{([^{}]*\|[^{}]*)\}")


def expand_spintax(text: str, rng: random.Random | None = None) -> str:
    """Раскрывает конструкции Spintax вида {Привет|Добрый день|Здравствуйте}, включая вложенные."""
    out = str(text or "")
    chooser = rng.choice if rng is not None else random.choice
    for _ in range(50):
        if not _SPINTAX_INNER_RE.search(out):
            break
        out = _SPINTAX_INNER_RE.sub(
            lambda m: chooser([opt.strip() for opt in m.group(1).split("|")]),
            out,
        )
    return out


_SOFTWARE_CATEGORIES = frozenset(
    {
        "saas",
        "b2b saas",
        "ai",
        "cex",
        "defi",
        "токен",
        "финтех",
        "fintech",
        "финансы / трейдинг",
        "инфра",
        "проп",
        "web3",
        "crypto",
    }
)

_ML_TRAINING_NOISE_RE = re.compile(
    r"(?:машинн\w*\s+обучен\w*|обучен\w*\s+с\s+подкреплен\w*|дообучен\w*|"
    r"обучен\w*\s+(?:модел\w*|нейросет\w*|llm|ии|агент\w*|робот\w*)|"
    r"обучен\w*,\s*тонк\w*\s+настройк\w*|тонк\w*\s+настройк\w*|"
    r"образовательн\w*\s+(?:клип\w*|контент\w*|ролик\w*|видео|шортс\w*)|"
    r"игров\w*\s+механик\w*|геймификац\w*|gamification|"
    r"\bof\s+course\b|\b(?:ai|ии)[\-\s]?коуч\w*|\bai[\-\s]?coach\w*|"
    r"курс(?:ы|а|ов|ам|ах)?\s+(?:валют\w*|крипт\w*|биткоин\w*|доллар\w*|рубл\w*|акци\w*|обмен\w*)|"
    r"бирж\w*,\s*курс\w*|"
    r"machine\s+learning|reinforcement\s+learning|model\s+training|robot\w*\s+training|training\s+robot\w*|fine[\-\s]?tun\w*)",
    re.IGNORECASE,
)

_AUDIENCE_EDTECH_RE = re.compile(
    r"(?:\b(?:edtech|education|educational|course|courses|academy|bootcamp|tutor|tutoring|"
    r"e-learning|coaching|mentorship|masterclass)\b|"
    r"\bобучен|(?<!\w)курс(?:ы|ов|ам|ах|\b)|инфопродукт|онлайн[\-\s]?школ|(?<!\w)школ[аыуе]|"
    r"академи|ментор|(?<!\w)коуч|репетитор|студент|ученик|образоват)",
    re.IGNORECASE,
)

_AUDIENCE_GAMING_NICHE_RE = re.compile(
    r"(?:\b(?:gaming|igaming|gamedev|game|games|esports|casino)\b|"
    r"\bигр|(?<!\w)гейм|казино|гемблинг|беттинг)",
    re.IGNORECASE,
)

_AUDIENCE_GAMING_DESC_RE = re.compile(
    r"(?:\b(?:game|games|gaming|gamedev|igaming|gameplay|multiplayer|shooter|puzzle|"
    r"rpg|mmorpg|roguelike|arcade|casino|slots|betting|esports|roblox)\b|"
    r"\bигр(?:а|ы|у|ой|овой|овые|оков)\b|геймдев|казино|гемблинг|беттинг|шутер|головоломк)",
    re.IGNORECASE,
)

_AUDIENCE_AUDIO_RE = re.compile(
    r"(?:\b(?:podcast|podcasts|podcaster|music|musician|audio|audiobook|radio|"
    r"spotify|soundcloud|playlist|playlists|listeners)\b|"
    r"подкаст|музык|аудио|радио|слушател)",
    re.IGNORECASE,
)

_AUDIENCE_ECOM_NICHE_RE = re.compile(
    r"(?:\b(?:e-com|ecom|ecommerce|e-commerce|d2c|retail|shopify|dropship|dropshipping|"
    r"agency|agencies|beauty|skincare|cosmetics|supplement|supplements|furniture|apparel|clothing|consulting)\b|"
    r"агентств|маркетплейс|дропшип|товар|косметик|пептид|мебел|пятновыводит|импорт|консалтинг)",
    re.IGNORECASE,
)

_AUDIENCE_ECOM_DESC_RE = re.compile(
    r"(?:\b(?:shopify|dropshipping|ecommerce|e-commerce|d2c|skincare|cosmetics|merch)\b|"
    r"интернет[\-\s]?магазин|дропшиппинг|маркетплейс|физическ\w*\s+товар)",
    re.IGNORECASE,
)


def _is_software_niche(cat_low: str, lead_niche_low: str) -> bool:
    if cat_low in _SOFTWARE_CATEGORIES or lead_niche_low in _SOFTWARE_CATEGORIES:
        return True
    if not cat_low and lead_niche_low:
        return bool(re.search(r"\b(?:saas|defi|web3|crypto|fintech|ai|crm)\b", lead_niche_low))
    return False


def infer_recipient_audience(recipient: dict) -> str:
    """Возвращает целевое слово ЦА ({buyers|students|users|players|listeners}) по нише и полям лида."""
    extra_fields = _extract_extra_fields(recipient)
    norm_extra: dict[str, str] = {}
    for k, v in extra_fields.items():
        ck = str(k or "").strip().lstrip("\ufeff").lower()
        if ck:
            norm_extra[ck] = str(v or "").strip()
            norm_extra[re.sub(r"[\s_\-]+", "_", ck)] = str(v or "").strip()

    for override_key in ("audience", "target_audience", "целевая аудитория", "целевая_аудитория", "ца"):
        raw_override = str(
            norm_extra.get(override_key)
            or recipient.get(override_key)
            or ""
        ).strip()
        if raw_override and "/" not in raw_override and "|" not in raw_override:
            return raw_override

    cat = str(
        recipient.get("category")
        or norm_extra.get("category")
        or norm_extra.get("категория")
        or ""
    ).strip()
    cat_low = cat.lower()
    lead_niche = str(recipient.get("lead_niche") or recipient.get("niche") or "").strip()
    lead_niche_low = lead_niche.lower()
    extra_niche = str(norm_extra.get("niche") or norm_extra.get("ниша") or "").strip()
    is_software = _is_software_niche(cat_low, lead_niche_low)

    company = str(recipient.get("company") or "").strip()
    their_angle = str(recipient.get("their_angle") or "").strip()
    raw_note = str(recipient.get("note") or "").strip()
    if "Наш угол:" in raw_note:
        raw_note = raw_note.split("Наш угол:", 1)[0].strip()

    product_text = f"{company} {their_angle}" if their_angle else f"{company} {raw_note}"
    clean_niche_and_desc = _ML_TRAINING_NOISE_RE.sub(
        " ", f"{cat} {lead_niche} {extra_niche} {product_text}"
    )
    clean_desc = _ML_TRAINING_NOISE_RE.sub(" ", product_text)

    if _AUDIENCE_EDTECH_RE.search(clean_niche_and_desc):
        return "students"

    if _AUDIENCE_GAMING_NICHE_RE.search(f"{cat_low} {lead_niche_low}"):
        return "players"
    if _AUDIENCE_GAMING_DESC_RE.search(clean_desc):
        return "players"
    if (
        "gaming" in extra_niche.lower()
        and not is_software
        and cat_low not in {"агентство", "медиа"}
    ):
        return "players"

    if cat_low in {"podcast", "music", "audio", "подкаст", "музыка", "аудио"}:
        return "listeners"
    if not is_software and _AUDIENCE_AUDIO_RE.search(clean_niche_and_desc):
        return "listeners"

    if cat_low in {"агентство", "agency", "agencies", "e-com", "ecom", "ecommerce", "d2c", "retail"}:
        return "buyers"
    if _AUDIENCE_ECOM_NICHE_RE.search(f"{cat_low} {lead_niche_low}"):
        return "buyers"
    if extra_niche.lower().startswith(("e-com", "agencies")) and not is_software:
        return "buyers"
    if not is_software and _AUDIENCE_ECOM_DESC_RE.search(clean_desc):
        return "buyers"

    return "users"


def render_template(
    template_text: str,
    recipient: dict,
    rng: random.Random | None = None,
    *,
    sanitize_brand: bool = True,
) -> str:
    text = str(template_text or "")
    name_val = (
        (recipient.get("name") or "").strip()
        or (recipient.get("company") or "").strip()
        or (recipient.get("username") or "").strip()
        or "коллега"
    )
    username_val = (recipient.get("username") or "").strip()
    company_val = (recipient.get("company") or "").strip()
    note_val = (recipient.get("note") or recipient.get("their_angle") or "").strip()
    phone_val = (recipient.get("phone") or "").strip()
    website_val = (recipient.get("website") or "").strip()
    category_val = (
        (recipient.get("category") or recipient.get("lead_niche") or recipient.get("niche") or "").strip()
    )
    their_angle_val = (recipient.get("their_angle") or "").strip()
    our_angle_val = (recipient.get("our_angle") or "").strip()
    hook_val = (recipient.get("hook") or "").strip()
    step1_val = (recipient.get("step1_text") or "").strip()
    step2_val = (recipient.get("step2_text") or "").strip()
    step3_val = (recipient.get("step3_text") or "").strip()
    audience_val = infer_recipient_audience(recipient)

    extra_fields = _extract_extra_fields(recipient)
    lookup_by_norm: dict[str, str] = {}
    for col_key, col_val in extra_fields.items():
        clean_k = col_key.strip().lstrip("\ufeff")
        if not clean_k:
            continue
        val_str = str(col_val or "").strip()
        lookup_by_norm[clean_k.lower()] = val_str
        lookup_by_norm[re.sub(r"[\s_\-]+", "_", clean_k.lower())] = val_str

    replacements = {
        "{first_touch}": step1_val,
        "{followup_1}": step2_val,
        "{followup_2}": step3_val,
        "{step1_text}": step1_val,
        "{step2_text}": step2_val,
        "{step3_text}": step3_val,
        "{name}": name_val,
        "{username}": username_val,
        "{company}": company_val,
        "{note}": note_val,
        "{phone}": phone_val,
        "{website}": website_val,
        "{category}": category_val,
        "{their_angle}": their_angle_val,
        "{our_angle}": our_angle_val,
        "{hook}": hook_val,
        "{audience}": audience_val,
        "{target_audience}": audience_val,
    }
    for col_key, col_val in extra_fields.items():
        token = f"{{{col_key}}}"
        if token not in replacements:
            replacements[token] = str(col_val or "").strip()

    for token, value in replacements.items():
        text = text.replace(token, value)

    def _replace_dynamic_token(match: re.Match) -> str:
        raw_token = match.group(1)
        clean_token = raw_token.strip().lstrip("\ufeff")
        if not clean_token or "|" in clean_token:
            return match.group(0)
        low = clean_token.lower()
        if low in lookup_by_norm:
            return lookup_by_norm[low]
        norm_underscore = re.sub(r"[\s_\-]+", "_", low)
        if norm_underscore in lookup_by_norm:
            return lookup_by_norm[norm_underscore]
        alias_field = HEADER_ALIASES.get(low)
        if alias_field and f"{{{alias_field}}}" in replacements:
            return replacements[f"{{{alias_field}}}"]
        if clean_token in recipient and recipient[clean_token] is not None:
            return str(recipient[clean_token]).strip()
        return match.group(0)

    text = re.sub(r"\{([^{}|]+)\}", _replace_dynamic_token, text)
    text = expand_spintax(text, rng=rng)

    lines = []
    brand_checked = _sanitize_legacy_brand(text) if sanitize_brand else text
    norm_text = brand_checked.replace("\u2028\n", "\n").replace("\u2028", "\n")
    for line in norm_text.splitlines():
        cleaned = re.sub(r"[ \t]{2,}", " ", line).strip()
        cleaned = re.sub(r"\s+([,!?.]|:(?![()DPp/\\|3])|;(?![()DPp]))", r"\1", cleaned)
        lines.append(cleaned)
    return "\n".join(lines).strip()



def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _add_hours_iso(iso_str: str | None, hours: int) -> str | None:
    dt = _parse_iso_dt(iso_str)
    if dt is None:
        return None
    target = dt + timedelta(hours=max(0, int(hours or 0)))
    return target.strftime("%Y-%m-%dT%H:%M:%S")


def _build_recipient_dialogs_index(conn) -> dict:
    by_peer_id: dict[int, list[dict]] = {}
    by_lead_id: dict[int, list[dict]] = {}
    by_uname: dict[str, list[dict]] = {}
    by_phone: dict[str, list[dict]] = {}
    for row in conn.execute("SELECT * FROM dialogs WHERE peer_type = 'user'").fetchall():
        d = as_dict(row)
        if not d or safe_int(d.get("id")) is None:
            continue
        pid = safe_int(d.get("peer_id"))
        if pid is not None:
            by_peer_id.setdefault(pid, []).append(d)
        lid = safe_int(d.get("lead_id"))
        if lid is not None:
            by_lead_id.setdefault(lid, []).append(d)
        u = clean_tg_username_lookup(d.get("username"))
        if u:
            by_uname.setdefault(u, []).append(d)
        ph = str(d.get("phone") or "").strip()
        if ph:
            by_phone.setdefault(ph, []).append(d)

    msgs_by_dlg: dict[int, list[dict]] = {}
    in_msgs_by_dlg: dict[int, list[dict]] = {}
    try:
        for mrow in conn.execute(
            "SELECT id, dialog_id, direction, sent_at FROM messages ORDER BY id DESC"
        ).fetchall():
            did_m = safe_int(mrow["dialog_id"])
            if did_m is None:
                continue
            bucket_all = msgs_by_dlg.setdefault(did_m, [])
            m_entry = {
                "id": int(mrow["id"] or 0),
                "direction": str(mrow["direction"] or ""),
                "sent_at": mrow["sent_at"],
            }
            if len(bucket_all) < 200:
                bucket_all.append(m_entry)
            if m_entry["direction"] == "in":
                bucket_in = in_msgs_by_dlg.setdefault(did_m, [])
                if len(bucket_in) < 200:
                    bucket_in.append(m_entry)
    except Exception:
        msgs_by_dlg = {}
        in_msgs_by_dlg = {}

    return {
        "by_peer_id": by_peer_id,
        "by_lead_id": by_lead_id,
        "by_uname": by_uname,
        "by_phone": by_phone,
        "msgs_by_dlg": msgs_by_dlg,
        "in_msgs_by_dlg": in_msgs_by_dlg,
    }


def _find_recipient_dialogs(
    conn,
    rec: dict,
    account_id: int | None = None,
    *,
    ignore_assigned_account: bool = False,
    dialogs_index: dict | None = None,
) -> list[dict]:
    if not isinstance(rec, dict):
        return []
    acc_ids = set()
    if not ignore_assigned_account:
        for raw_aid in (account_id, rec.get("sent_account_id"), rec.get("assigned_account_id")):
            aid_val = safe_int(raw_aid)
            if aid_val:
                acc_ids.add(aid_val)

    tg_uid = safe_int(rec.get("telegram_user_id"))
    rec_lid = safe_int(rec.get("lead_id"))
    clean_u = clean_tg_username_lookup(rec.get("username")) if rec.get("username") else ""
    phone_str = str(rec.get("phone") or "").strip() if rec.get("phone") else ""
    peer_cand = None
    if phone_str:
        phone_digits = re.sub(r"\D", "", phone_str)
        peer_cand = int(phone_digits[-15:]) if phone_digits and len(phone_digits) >= 7 else -1

    if dialogs_index is not None:
        if not (tg_uid or rec_lid or clean_u or phone_str):
            return []
        seen_ids: set[int] = set()
        found: list[dict] = []
        cand_lists: list[list[dict]] = []
        if tg_uid:
            cand_lists.append(dialogs_index["by_peer_id"].get(tg_uid, []))
        if rec_lid:
            cand_lists.append(dialogs_index["by_lead_id"].get(rec_lid, []))
        if clean_u:
            cand_lists.append(dialogs_index["by_uname"].get(clean_u, []))
        if phone_str:
            cand_lists.append(dialogs_index["by_phone"].get(phone_str, []))
            if peer_cand is not None and peer_cand != -1:
                cand_lists.append(dialogs_index["by_peer_id"].get(peer_cand, []))
        for bucket in cand_lists:
            for d in bucket:
                did = int(d["id"])
                if did in seen_ids:
                    continue
                if acc_ids and safe_int(d.get("account_id")) not in acc_ids:
                    continue
                seen_ids.add(did)
                found.append(d)
        return found

    match_clauses = []
    match_params = []
    if tg_uid:
        match_clauses.append("peer_id = ?")
        match_params.append(tg_uid)
    if rec_lid:
        match_clauses.append("lead_id = ?")
        match_params.append(rec_lid)
    if clean_u:
        match_clauses.append(
            f"(username IS NOT NULL AND {sql_norm_tg_username_expr('username')} = ?)"
        )
        match_params.append(clean_u)
    if phone_str:
        match_clauses.append("(phone = ? OR peer_id = ?)")
        match_params.extend([phone_str, peer_cand])

    if not match_clauses:
        return []

    sql = f"SELECT * FROM dialogs WHERE peer_type = 'user' AND ({' OR '.join(match_clauses)})"
    params = list(match_params)
    if acc_ids:
        ph = ",".join("?" for _ in acc_ids)
        sql += f" AND account_id IN ({ph})"
        params.extend(sorted(acc_ids))
    rows = conn.execute(sql, params).fetchall()
    return [d for d in (as_dict(r) for r in rows) if d and safe_int(d.get("id")) is not None]


def _norm_ts(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    candidate = raw
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        pass
    return raw[:19].replace(" ", "T")


def _dialog_has_client_reply(
    conn, dialog: dict, rec: dict, *, dialogs_index: dict | None = None
) -> bool:
    if not isinstance(dialog, dict) or not isinstance(rec, dict):
        return False
    current_step = safe_int(rec.get("current_step"), 0) or 0
    last_sent_at = rec.get("last_sent_at")
    if current_step < 1 and not last_sent_at:
        return False
    ref_ts = _norm_ts(last_sent_at or rec.get("created_at"))
    dlg_id = safe_int(dialog.get("id"))

    if dlg_id is None:
        in_rows = []
    elif isinstance(dialogs_index, dict) and isinstance(dialogs_index.get("in_msgs_by_dlg"), dict):
        in_rows = dialogs_index["in_msgs_by_dlg"].get(dlg_id, [])
    else:
        in_rows = conn.execute(
            "SELECT sent_at FROM messages WHERE dialog_id = ? AND direction = 'in' ORDER BY id DESC LIMIT 200",
            (dlg_id,),
        ).fetchall()
    if (safe_int(dialog.get("last_from_peer"), 0) or 0) == 1:
        dlg_last_at = _norm_ts(dialog.get("last_message_at"))
        if ref_ts and dlg_last_at:
            if dlg_last_at >= ref_ts:
                return True
        elif not dlg_last_at and (not ref_ts or (dlg_id is not None and not in_rows)):
            return True

    if dlg_id is None:
        return False
    if ref_ts:
        for row in in_rows:
            in_ts = _norm_ts(row["sent_at"])
            if in_ts and in_ts >= ref_ts:
                return True
    elif current_step >= 1 and in_rows:
        return True
    return False


def _dialog_is_unread_awaiting_reply(
    conn, dialog: dict, rec: dict, *, dialogs_index: dict | None = None
) -> bool:
    if not _dialog_has_client_reply(conn, dialog, rec, dialogs_index=dialogs_index):
        return False
    if int(dialog.get("last_from_peer") or 0) != 1:
        return False
    if int(dialog.get("unread_count") or 0) <= 0:
        return False
    raw_dlg_id = dialog.get("id")
    if raw_dlg_id is None:
        return True
    try:
        dlg_id = int(raw_dlg_id)
    except (TypeError, ValueError):
        return True
    dlg_last_at = _norm_ts(dialog.get("last_message_at"))
    if isinstance(dialogs_index, dict) and isinstance(dialogs_index.get("msgs_by_dlg"), dict):
        msg_rows = dialogs_index["msgs_by_dlg"].get(dlg_id, [])
    else:
        msg_rows = conn.execute(
            "SELECT id, direction, sent_at FROM messages WHERE dialog_id = ? ORDER BY id DESC LIMIT 200",
            (dlg_id,),
        ).fetchall()
    if not msg_rows:
        return True

    def _msg_sort_key(row):
        return (_norm_ts(row["sent_at"]), int(row["id"] or 0))

    latest = max(msg_rows, key=_msg_sort_key)
    if str(latest["direction"] or "") == "out":
        latest_ts = _norm_ts(latest["sent_at"])
        if not (dlg_last_at and latest_ts and dlg_last_at > latest_ts):
            return False

    in_rows = [r for r in msg_rows if str(r["direction"] or "") == "in"]
    out_rows = [r for r in msg_rows if str(r["direction"] or "") == "out"]
    if in_rows and out_rows:
        last_in = max(in_rows, key=_msg_sort_key)
        last_out = max(out_rows, key=_msg_sort_key)
        in_ts = _norm_ts(last_in["sent_at"])
        out_ts = _norm_ts(last_out["sent_at"])
        if out_ts and in_ts and out_ts > in_ts:
            if not (dlg_last_at and dlg_last_at > out_ts):
                return False
    return True


def _latest_dialog_in_meta(conn, matched_dlg: dict | None) -> tuple[int | None, str | None]:
    incoming_tg_msg_id: int | None = None
    incoming_sent_at: str | None = None
    if not isinstance(matched_dlg, dict):
        return None, None
    raw_dlg_id = matched_dlg.get("id")
    if raw_dlg_id is not None:
        try:
            in_rows = conn.execute(
                """
                SELECT id, telegram_message_id, sent_at
                FROM messages
                WHERE dialog_id = ? AND direction = 'in'
                ORDER BY id DESC
                LIMIT 200
                """,
                (int(raw_dlg_id),),
            ).fetchall()
            if in_rows:
                best = max(
                    in_rows,
                    key=lambda r: (_norm_ts(r["sent_at"]), int(r["id"] or 0)),
                )
                if best["telegram_message_id"] is not None:
                    incoming_tg_msg_id = int(best["telegram_message_id"])
                norm_in = _norm_ts(best["sent_at"])
                if norm_in:
                    incoming_sent_at = norm_in
        except (TypeError, ValueError):
            pass
    if incoming_sent_at is None and int(matched_dlg.get("last_from_peer") or 0) == 1:
        norm_dlg_at = _norm_ts(matched_dlg.get("last_message_at"))
        if norm_dlg_at:
            incoming_sent_at = norm_dlg_at
    return incoming_tg_msg_id, incoming_sent_at


_CONTACTED_NON_HYGIENE_FAILED_SQL = (
    "(status = 'failed' AND COALESCE(current_step, 0) >= 1 "
    "AND COALESCE(last_sent_at, '') != '' "
    "AND COALESCE(error_text, '') NOT IN ('uncontacted_personal_chat_hygiene_v11', 'pre_softugc_personal_dm_hygiene_v11'))"
)


def _stop_recipient_and_lead_quietly(
    conn,
    *,
    rec: dict,
    matched_dlg: dict | None,
    peer_id: Any,
    lead_id: Any,
    min_sent_at: str | None = None,
) -> int:
    now = utc_now()
    norm_min = _norm_ts(min_sent_at)
    rec_last_sent = _norm_ts(rec.get("last_sent_at"))
    if norm_min and rec_last_sent and rec_last_sent > norm_min:
        return 0

    eligible_ids: list[int] = []
    seen_ids: set[int] = set()

    def _collect_eligible(rows) -> None:
        for row in rows:
            rid = int(row["id"])
            if rid in seen_ids:
                continue
            row_sent = _norm_ts(row["last_sent_at"])
            if norm_min and row_sent and row_sent > norm_min:
                continue
            seen_ids.add(rid)
            eligible_ids.append(rid)

    rec_id = rec.get("id")
    if rec_id is not None:
        _collect_eligible(
            conn.execute(
                f"""
                SELECT id, last_sent_at FROM campaign_recipients
                WHERE id = ? AND (status IN ('pending', 'in_progress', 'completed') OR {_CONTACTED_NON_HYGIENE_FAILED_SQL})
                """,
                (int(rec_id),),
            ).fetchall()
        )
    if lead_id is not None:
        _collect_eligible(
            conn.execute(
                f"""
                SELECT id, last_sent_at FROM campaign_recipients
                WHERE lead_id = ? AND (status IN ('pending', 'in_progress', 'completed') OR {_CONTACTED_NON_HYGIENE_FAILED_SQL})
                """,
                (int(lead_id),),
            ).fetchall()
        )
    peer_int = 0
    if peer_id is not None:
        try:
            peer_int = int(peer_id)
        except (TypeError, ValueError):
            peer_int = 0
    if peer_int > 0:
        _collect_eligible(
            conn.execute(
                f"""
                SELECT id, last_sent_at FROM campaign_recipients
                WHERE telegram_user_id = ? AND (status IN ('pending', 'in_progress', 'completed') OR {_CONTACTED_NON_HYGIENE_FAILED_SQL})
                """,
                (peer_int,),
            ).fetchall()
        )

    if eligible_ids:
        ph = ",".join("?" for _ in eligible_ids)
        conn.execute(
            f"UPDATE campaign_recipients SET status = 'replied', updated_at = ? WHERE id IN ({ph})",
            [now, *eligible_ids],
        )

    if lead_id is not None:
        conn.execute(
            """
            UPDATE leads
            SET status = 'talking',
                airtable_status = CASE
                    WHEN COALESCE(airtable_status, '') IN ('', 'Not started', 'Waiting') THEN 'In conversation'
                    ELSE airtable_status
                END,
                updated_at = ?
            WHERE id = ? AND status IN ('new', 'waiting')
            """,
            (now, int(lead_id)),
        )
    if peer_int > 0:
        conn.execute(
            """
            UPDATE leads
            SET status = 'talking',
                airtable_status = CASE
                    WHEN COALESCE(airtable_status, '') IN ('', 'Not started', 'Waiting') THEN 'In conversation'
                    ELSE airtable_status
                END,
                updated_at = ?
            WHERE telegram_user_id = ? AND status IN ('new', 'waiting')
            """,
            (now, peer_int),
        )
    raw_dlg_id = matched_dlg.get("id") if isinstance(matched_dlg, dict) else None
    if raw_dlg_id is not None and lead_id is not None:
        try:
            conn.execute(
                "UPDATE dialogs SET lead_id = ? WHERE id = ? AND lead_id IS NULL",
                (int(lead_id), int(raw_dlg_id)),
            )
            conn.execute(
                "UPDATE leads SET dialog_id = COALESCE(dialog_id, ?) WHERE id = ?",
                (int(raw_dlg_id), int(lead_id)),
            )
        except (TypeError, ValueError):
            pass
    return len(eligible_ids)


def _stop_outreach_from_dialog_sync(
    conn,
    rec: dict,
    matched_dlg: dict | None,
    *,
    account_id: int | None = None,
    notify: bool = True,
    opener=None,
) -> bool:
    eff_account_id = (
        (matched_dlg.get("account_id") if matched_dlg else None)
        or rec.get("sent_account_id")
        or rec.get("assigned_account_id")
        or account_id
    )
    eff_peer_id = (matched_dlg.get("peer_id") if matched_dlg else None) or rec.get("telegram_user_id")
    eff_username = (matched_dlg.get("username") if matched_dlg else None) or rec.get("username")
    eff_phone = (matched_dlg.get("phone") if matched_dlg else None) or rec.get("phone")
    eff_lead_id = (matched_dlg.get("lead_id") if matched_dlg else None) or rec.get("lead_id")
    preview = matched_dlg.get("last_message_preview") if matched_dlg else None

    incoming_tg_msg_id, incoming_sent_at = _latest_dialog_in_meta(conn, matched_dlg)
    rec_last_sent = _norm_ts(rec.get("last_sent_at"))
    if incoming_sent_at and rec_last_sent and rec_last_sent > incoming_sent_at:
        return False

    try:
        sig = inspect.signature(stop_outreach_on_reply)
        params = sig.parameters
    except (TypeError, ValueError):
        params = {}

    if not notify and "notify" not in params:
        return (
            _stop_recipient_and_lead_quietly(
                conn,
                rec=rec,
                matched_dlg=matched_dlg,
                peer_id=eff_peer_id,
                lead_id=eff_lead_id,
                min_sent_at=incoming_sent_at,
            )
            > 0
        )

    kwargs: dict[str, Any] = {
        "account_id": eff_account_id,
        "peer_id": eff_peer_id,
        "username": eff_username,
        "phone": eff_phone,
        "lead_id": eff_lead_id,
        "preview": preview,
    }
    if "opener" in params:
        kwargs["opener"] = opener
    if "min_sent_at" in params and incoming_sent_at:
        kwargs["min_sent_at"] = incoming_sent_at
    if "notify" in params:
        kwargs["notify"] = notify
    if "incoming_unread" in params:
        kwargs["incoming_unread"] = notify
    if "telegram_message_id" in params and incoming_tg_msg_id is not None:
        kwargs["telegram_message_id"] = incoming_tg_msg_id
    if "incoming_sent_at" in params and incoming_sent_at:
        kwargs["incoming_sent_at"] = incoming_sent_at
    if "source" in params:
        kwargs["source"] = "outreach_sync"
    if "is_bot" in params:
        kwargs["is_bot"] = bool(matched_dlg.get("is_bot")) if matched_dlg else False

    stopped = stop_outreach_on_reply(conn, **kwargs)
    if isinstance(stopped, int) and not isinstance(stopped, bool) and stopped == 0:
        return False
    if not notify:
        _stop_recipient_and_lead_quietly(
            conn,
            rec=rec,
            matched_dlg=matched_dlg,
            peer_id=eff_peer_id,
            lead_id=eff_lead_id,
            min_sent_at=incoming_sent_at,
        )
    return True


def _sync_campaign_replies(
    conn,
    campaign_id: int,
    account_id: int | None = None,
    opener=None,
    *,
    dialogs_index: dict | None = None,
) -> int:
    if getattr(conn, "_is_readonly_conn", False):
        return 0
    rows = conn.execute(
        f"""
        SELECT * FROM campaign_recipients
        WHERE campaign_id = ?
          AND (
              status IN ('pending', 'in_progress', 'completed')
              OR {_CONTACTED_NON_HYGIENE_FAILED_SQL}
          )
        """,
        (campaign_id,),
    ).fetchall()
    if not rows:
        return 0
    idx = dialogs_index if dialogs_index is not None else _build_recipient_dialogs_index(conn)
    replied_now = 0
    now = utc_now()
    for row in rows:
        rec = as_dict(row)
        rec_id = safe_int(rec.get("id")) if rec else None
        if not rec or rec_id is None:
            continue
        if str(rec.get("status") or "").strip().lower() == "pending":
            if (safe_int(rec.get("current_step"), 0) or 0) < 1 and not rec.get("last_sent_at"):
                continue
        elif not is_recipient_contacted_outreach(
            rec.get("status"),
            rec.get("current_step"),
            rec.get("last_sent_at"),
            rec.get("error_text"),
        ):
            continue
        dialogs = _find_recipient_dialogs(conn, rec, account_id=account_id, dialogs_index=idx)
        replied_dialogs = [
            d for d in dialogs if _dialog_has_client_reply(conn, d, rec, dialogs_index=idx)
        ]
        if not replied_dialogs:
            # Also check across any account if reply landed on a sibling session
            dialogs_any = _find_recipient_dialogs(
                conn,
                rec,
                account_id=None,
                ignore_assigned_account=True,
                dialogs_index=idx,
            )
            replied_dialogs = [
                d
                for d in dialogs_any
                if _dialog_has_client_reply(conn, d, rec, dialogs_index=idx)
            ]
        if replied_dialogs:
            unread_dialogs = [
                d
                for d in replied_dialogs
                if _dialog_is_unread_awaiting_reply(conn, d, rec, dialogs_index=idx)
            ]
            matched_dlg = unread_dialogs[0] if unread_dialogs else replied_dialogs[0]
            if _stop_outreach_from_dialog_sync(
                conn,
                rec,
                matched_dlg,
                account_id=account_id,
                notify=bool(unread_dialogs),
                opener=opener,
            ):
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET status = 'replied', updated_at = ?
                    WHERE id = ?
                    """,
                    (now, rec_id),
                )
                record_source_send_outcome(conn, rec, outcome="replied")
                replied_now += 1
    if replied_now:
        conn.commit()
    return replied_now


def heal_transient_failed_recipients(conn, campaign_id: int | None = None) -> int:
    now = utc_now()
    all_camps = [
        as_dict(r)
        for r in conn.execute(
            "SELECT id, name, leadgen_sources_json FROM campaigns"
        ).fetchall()
    ]
    vac_cids = {int(c["id"]) for c in all_camps if is_vacancy_campaign(c)}
    if campaign_id is not None:
        if int(campaign_id) in vac_cids:
            return 0
        where_camp = "AND campaign_id = ?"
        params: tuple = (now, int(campaign_id))
    elif vac_cids:
        ph_vac = ",".join("?" for _ in sorted(vac_cids))
        where_camp = f"AND campaign_id NOT IN ({ph_vac})"
        params = (now, *sorted(vac_cids))
    else:
        where_camp = ""
        params = (now,)
    cur = conn.execute(
        f"""
        UPDATE campaign_recipients
        SET status = CASE WHEN COALESCE(current_step, 0) >= 1 THEN 'in_progress' ELSE 'pending' END,
            error_text = NULL,
            updated_at = ?
        WHERE status = 'failed'
          {where_camp}
          AND (
              error_text LIKE '%InvokeWithLayerRequest%'
              OR error_text LIKE '%ConnectionLayerInvalid%'
              OR error_text LIKE '%authorization key%'
              OR error_text LIKE '%two different IP addresses%'
              OR error_text LIKE '%AuthKey%'
              OR error_text LIKE '%Could not find the input entity%'
              OR error_text LIKE '%PeerUser%'
              OR error_text LIKE '%Сессия %'
              OR error_text LIKE '%Нет связи%'
              OR error_text LIKE '%TimedOut%'
              OR error_text LIKE '%Timeout%'
              OR error_text LIKE '%Таймаут%'
              OR error_text LIKE '%A wait of %'
              OR error_text LIKE '%SpamBot%'
              OR error_text LIKE '%cannot message non-contacts%'
              OR error_text LIKE '%spam-reported%'
              OR error_text LIKE '%limited until%'
              OR error_text LIKE '%account is now limited%'
              OR error_text LIKE '%PeerFlood%'
              OR error_text LIKE '%PEER_FLOOD%'
              OR error_text LIKE '%Too many requests%'
          )
        """,
        params,
    )
    healed = int(cur.rowcount or 0)
    if healed > 0:
        cand_camps = conn.execute(
            f"""
            SELECT id, name, leadgen_sources_json FROM campaigns
            WHERE status = 'completed'
              {"AND id = ?" if campaign_id is not None else ""}
              AND EXISTS (
                  SELECT 1 FROM campaign_recipients cr
                  WHERE cr.campaign_id = campaigns.id
                    AND cr.status IN ('pending', 'in_progress')
              )
            """,
            (campaign_id,) if campaign_id is not None else (),
        ).fetchall()
        wake_ids = [
            int(r["id"])
            for r in cand_camps
            if not is_vacancy_campaign(as_dict(r))
        ]
        if wake_ids:
            ph_wake = ",".join("?" for _ in wake_ids)
            conn.execute(
                f"UPDATE campaigns SET status = 'running', updated_at = ? WHERE id IN ({ph_wake})",
                (now, *wake_ids),
            )
        conn.commit()
    return healed


_SPAMBOT_PROBE_CACHE: dict[tuple[str, int, str], tuple[float, dict]] = {}
_SPAMBOT_LAST_PROBE_TS: dict[tuple[str, int], float] = {}
_SPAMBOT_PROBE_BACKOFF_UNTIL: dict[tuple[str, int], float] = {}
_SPAMBOT_PROBE_COOLDOWN_SEC = 1800.0
_SPAMBOT_UNKNOWN_COOLDOWN_SEC = 3600.0
_SPAMBOT_WARM_RECHECK_SEC = 43200.0
_SPAMBOT_EXPIRED_RETRY_SEC = 1800.0
_ACCOUNT_COOLDOWN_UNTIL: dict[tuple[str, int], float] = {}
_FLOOD_WAIT_SEC_RE = re.compile(
    r"(?:wait\s+of\s+(\d+)\s+seconds|flood_?wait_?(\d+))",
    re.IGNORECASE,
)


def _db_ident(conn) -> str:
    try:
        db_row = conn.execute("PRAGMA database_list").fetchone()
        return str(db_row[2] or id(conn)) if db_row is not None else str(id(conn))
    except Exception:
        return str(id(conn))


def _spambot_cache_key(conn, account_id: int, session_path: str) -> tuple[str, int, str]:
    return (_db_ident(conn), int(account_id), str(session_path))


def _now_epoch_ts(*, now_iso: str | None = None, now_dt: datetime | None = None) -> float:
    if isinstance(now_dt, datetime):
        dt = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    parsed = _parse_iso_dt(now_iso or utc_now())
    if parsed is not None:
        return parsed.timestamp()
    return time.time()


def _extract_flood_wait_seconds(exc: BaseException | None) -> int:
    if exc is None:
        return 0
    for obj in (exc, getattr(exc, "__cause__", None)):
        if obj is None:
            continue
        sec_attr = getattr(obj, "seconds", None)
        if isinstance(sec_attr, (int, float)) and sec_attr > 0:
            return int(sec_attr)
        m = _FLOOD_WAIT_SEC_RE.search(str(obj))
        if m:
            raw_num = m.group(1) or m.group(2)
            if raw_num and raw_num.isdigit():
                return int(raw_num)
    return 0


def set_account_cooldown(
    conn,
    account_id: int,
    wait_seconds: int | float = 0,
    *,
    now_iso: str | None = None,
    now_dt: datetime | None = None,
) -> float:
    base_ts = _now_epoch_ts(now_iso=now_iso, now_dt=now_dt)
    until_ts = base_ts + max(float(wait_seconds or 0), 300.0)
    _ACCOUNT_COOLDOWN_UNTIL[(_db_ident(conn), int(account_id))] = until_ts
    try:
        _set_kv(conn, f"account_cooldown_until:{int(account_id)}", str(until_ts))
        if conn is not None:
            conn.commit()
    except Exception:
        pass
    return until_ts


def set_account_cooldown_until(
    conn,
    account_id: int,
    until_utc: str | datetime | float | None,
) -> float | None:
    if until_utc is None:
        return None
    until_ts: float | None = None
    if isinstance(until_utc, (int, float)):
        until_ts = float(until_utc)
    elif isinstance(until_utc, datetime):
        dt = until_utc if until_utc.tzinfo is not None else until_utc.replace(tzinfo=timezone.utc)
        until_ts = dt.timestamp()
    elif isinstance(until_utc, str):
        parsed = _parse_iso_dt(until_utc)
        if parsed is not None:
            until_ts = parsed.timestamp()
    if until_ts is None:
        return None
    _ACCOUNT_COOLDOWN_UNTIL[(_db_ident(conn), int(account_id))] = until_ts
    try:
        _set_kv(conn, f"account_cooldown_until:{int(account_id)}", str(until_ts))
        conn.commit()
    except Exception:
        pass
    return until_ts


def get_account_cooldown_until(
    conn,
    account_id: int,
    *,
    now_iso: str | None = None,
    now_dt: datetime | None = None,
) -> float | None:
    key = (_db_ident(conn), int(account_id))
    until_ts = _ACCOUNT_COOLDOWN_UNTIL.get(key)
    if until_ts is None and conn is not None:
        raw_kv = _get_kv(conn, f"account_cooldown_until:{int(account_id)}", None)
        if raw_kv:
            try:
                until_ts = float(raw_kv)
                _ACCOUNT_COOLDOWN_UNTIL[key] = until_ts
            except (TypeError, ValueError):
                until_ts = None
    if until_ts is None:
        return None
    if until_ts > _now_epoch_ts(now_iso=now_iso, now_dt=now_dt):
        return until_ts
    _ACCOUNT_COOLDOWN_UNTIL.pop(key, None)
    try:
        if conn is not None:
            conn.execute(
                "DELETE FROM kv_settings WHERE key = ?",
                (f"account_cooldown_until:{int(account_id)}",),
            )
            conn.commit()
    except Exception:
        pass
    return None


def clear_account_cooldown(conn, account_id: int) -> None:
    _ACCOUNT_COOLDOWN_UNTIL.pop((_db_ident(conn), int(account_id)), None)
    try:
        if conn is not None:
            conn.execute(
                "DELETE FROM kv_settings WHERE key = ?",
                (f"account_cooldown_until:{int(account_id)}",),
            )
            conn.commit()
    except Exception:
        pass


def get_spambot_last_probe_ts(conn, account_id: int) -> float | None:
    key = (_db_ident(conn), int(account_id))
    if conn is not None:
        try:
            raw_kv = _get_kv(conn, f"spambot_last_probe_ts:{int(account_id)}", None)
            if raw_kv:
                ts_val = float(raw_kv)
                _SPAMBOT_LAST_PROBE_TS[key] = ts_val
                return ts_val
            _SPAMBOT_LAST_PROBE_TS.pop(key, None)
            return None
        except (sqlite3.OperationalError, TypeError, ValueError):
            pass
    return _SPAMBOT_LAST_PROBE_TS.get(key)


def set_spambot_last_probe_ts(conn, account_id: int, ts_epoch: float) -> float:
    ts_val = float(ts_epoch)
    _SPAMBOT_LAST_PROBE_TS[(_db_ident(conn), int(account_id))] = ts_val
    try:
        if conn is not None:
            _set_kv(conn, f"spambot_last_probe_ts:{int(account_id)}", str(ts_val))
            conn.commit()
    except Exception:
        pass
    return ts_val


def clear_spambot_last_probe_ts(conn, account_id: int) -> None:
    _SPAMBOT_LAST_PROBE_TS.pop((_db_ident(conn), int(account_id)), None)
    try:
        if conn is not None:
            conn.execute(
                "DELETE FROM kv_settings WHERE key = ?",
                (f"spambot_last_probe_ts:{int(account_id)}",),
            )
            conn.commit()
    except Exception:
        pass


def get_spambot_probe_backoff_until(
    conn,
    account_id: int,
    *,
    now_dt: datetime | None = None,
) -> float | None:
    key = (_db_ident(conn), int(account_id))
    until_ts: float | None = None
    if conn is not None:
        try:
            raw_kv = _get_kv(conn, f"spambot_probe_backoff_until:{int(account_id)}", None)
            if raw_kv:
                until_ts = float(raw_kv)
                _SPAMBOT_PROBE_BACKOFF_UNTIL[key] = until_ts
            else:
                _SPAMBOT_PROBE_BACKOFF_UNTIL.pop(key, None)
                return None
        except (sqlite3.OperationalError, TypeError, ValueError):
            until_ts = _SPAMBOT_PROBE_BACKOFF_UNTIL.get(key)
    else:
        until_ts = _SPAMBOT_PROBE_BACKOFF_UNTIL.get(key)
    if until_ts is None:
        return None
    if until_ts > _now_epoch_ts(now_dt=now_dt):
        return until_ts
    clear_spambot_probe_backoff_until(conn, account_id)
    return None


def set_spambot_probe_backoff_until(conn, account_id: int, until_ts: float) -> float:
    ts_val = float(until_ts)
    _SPAMBOT_PROBE_BACKOFF_UNTIL[(_db_ident(conn), int(account_id))] = ts_val
    try:
        if conn is not None:
            _set_kv(conn, f"spambot_probe_backoff_until:{int(account_id)}", str(ts_val))
            conn.commit()
    except Exception:
        pass
    return ts_val


def clear_spambot_probe_backoff_until(conn, account_id: int) -> None:
    _SPAMBOT_PROBE_BACKOFF_UNTIL.pop((_db_ident(conn), int(account_id)), None)
    try:
        if conn is not None:
            conn.execute(
                "DELETE FROM kv_settings WHERE key = ?",
                (f"spambot_probe_backoff_until:{int(account_id)}",),
            )
            conn.commit()
    except Exception:
        pass


def format_spambot_last_error(
    reply_txt: str | None,
    *,
    limited_until_utc: str | None = None,
    fallback: str = "",
    max_len: int = 500,
) -> str:
    body = str(reply_txt or "").strip() or str(fallback or "").strip()
    body = re.sub(r"^(?:@spambot\s*:\s*)+", "", body, flags=re.IGNORECASE).strip()
    base = f"@SpamBot: {body}".strip() if body else "@SpamBot"
    until_clean = str(limited_until_utc or "").strip()
    if not until_clean:
        return base[:max_len]
    if len(base) <= max_len:
        existing = parse_spambot_details(base)
        if existing.get("limited_until_utc") == until_clean:
            return base
    suffix = f" [до {until_clean}]"
    if len(suffix) >= max_len:
        return suffix[:max_len]
    head_budget = max_len - len(suffix)
    head = base[:head_budget].rstrip()
    candidate = f"{head}{suffix}"
    if parse_spambot_details(candidate).get("limited_until_utc") == until_clean:
        return candidate
    # Avoid decoy earlier dates in truncated head overriding the real unlock timestamp in .search().
    prefix = f"@SpamBot: [до {until_clean}] "
    if len(prefix) >= max_len:
        return prefix[:max_len]
    return f"{prefix}{body[: max_len - len(prefix)].rstrip()}"


def _should_probe_frozen_spambot(
    conn,
    account_id: int,
    session_path: str,
    last_error: str | None,
    *,
    eff_now: datetime,
) -> bool:
    eff_now_ts = eff_now.timestamp()
    if get_account_cooldown_until(conn, account_id, now_dt=eff_now) is not None:
        return False
    if get_spambot_probe_backoff_until(conn, account_id, now_dt=eff_now) is not None:
        return False
    err_details = parse_spambot_details(last_error, now_utc=eff_now)
    is_expired_limit = bool(err_details["is_expired_limit"])
    exp_dt = _parse_iso_dt(err_details.get("limited_until_utc")) if is_expired_limit else None
    last_probe_ts = get_spambot_last_probe_ts(conn, account_id)
    first_post_expiry_probe = bool(
        is_expired_limit
        and exp_dt is not None
        and (last_probe_ts is None or last_probe_ts < exp_dt.timestamp())
    )
    if first_post_expiry_probe:
        return True
    req_gap = _SPAMBOT_EXPIRED_RETRY_SEC if is_expired_limit else _SPAMBOT_WARM_RECHECK_SEC
    if last_probe_ts is not None and (eff_now_ts - last_probe_ts) < req_gap:
        return False
    cache_key = _spambot_cache_key(conn, account_id, session_path)
    cached = _SPAMBOT_PROBE_CACHE.get(cache_key)
    if cached is not None and (time.monotonic() - cached[0]) < req_gap:
        return False
    return True


def _apply_frozen_spambot_probe_outcome(
    conn,
    account_id: int,
    session_path: str,
    sb_res: dict,
    *,
    eff_now: datetime,
    write_health: bool = True,
) -> None:
    cache_key = _spambot_cache_key(conn, account_id, session_path)
    now_mono = time.monotonic()
    eff_now_ts = eff_now.timestamp()
    if sb_res.get("limited") is not None and sb_res.get("ok") is not False:
        _SPAMBOT_PROBE_CACHE[cache_key] = (now_mono, sb_res)
    else:
        _SPAMBOT_PROBE_CACHE[cache_key] = (
            now_mono - (_SPAMBOT_WARM_RECHECK_SEC - _SPAMBOT_UNKNOWN_COOLDOWN_SEC),
            sb_res,
        )
        set_spambot_probe_backoff_until(
            conn, account_id, eff_now_ts + _SPAMBOT_UNKNOWN_COOLDOWN_SEC
        )
        return

    if sb_res.get("limited") is False:
        clear_account_cooldown(conn, account_id)
        clear_spambot_last_probe_ts(conn, account_id)
        clear_spambot_probe_backoff_until(conn, account_id)
        if write_health:
            record_account_health_transition(conn, account_id, "active", None)
    elif sb_res.get("limited") is True:
        until_str = sb_res.get("limited_until_utc")
        until_dt = _parse_iso_dt(until_str) if until_str else None
        if until_dt is not None and until_dt > eff_now:
            set_account_cooldown_until(conn, account_id, until_str)
            set_spambot_probe_backoff_until(conn, account_id, until_dt.timestamp())
        else:
            # Indefinite/still-expired limit: back off @SpamBot probes for 12h WITHOUT
            # setting account_cooldown_until so Step-0 pending leads still fail over.
            set_spambot_probe_backoff_until(
                conn, account_id, eff_now_ts + _SPAMBOT_WARM_RECHECK_SEC
            )
        reply_txt = str(sb_res.get("reply_text") or "").strip()
        if write_health and (reply_txt or until_str):
            record_account_health_transition(
                conn,
                account_id,
                "frozen",
                format_spambot_last_error(
                    reply_txt, limited_until_utc=until_str, max_len=500
                ),
            )


async def _call_probe_spambot(
    gateway, session_path: str, *, now_utc: datetime | None = None
) -> dict:
    probe_fn = getattr(gateway, "probe_spambot")
    accepts_now = False
    try:
        sig = inspect.signature(probe_fn)
        accepts_now = "now_utc" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_now = False

    if accepts_now:
        res = await probe_fn(session_path, now_utc=now_utc)
    else:
        res = await probe_fn(session_path)
    if not isinstance(res, dict):
        return {"ok": False, "limited": None, "limited_until_utc": None, "reply_text": ""}
    out = dict(res)
    reply_txt = str(out.get("reply_text") or "").strip()
    if reply_txt and "limited_until_utc" not in out:
        details = parse_spambot_details(reply_txt, now_utc=now_utc)
        out.setdefault("limited_until_utc", details["limited_until_utc"])
        out.setdefault("is_expired_limit", details["is_expired_limit"])
        if details["is_expired_limit"]:
            out["limited"] = False
            out["expired_limit_cleared"] = True
    return out


def _tg_cold_interval_seconds(account_id: int, last_sent_iso: str) -> int:
    raw_min = str(os.environ.get("TG_MIN_COLD_INTERVAL_SECONDS", "") or "").strip()
    raw_max = str(os.environ.get("TG_MAX_COLD_INTERVAL_SECONDS", "") or "").strip()
    try:
        min_s = int(raw_min) if raw_min else TG_MIN_COLD_INTERVAL_SECONDS
    except ValueError:
        min_s = TG_MIN_COLD_INTERVAL_SECONDS
    try:
        max_s = int(raw_max) if raw_max else TG_MAX_COLD_INTERVAL_SECONDS
    except ValueError:
        max_s = TG_MAX_COLD_INTERVAL_SECONDS
    if min_s <= 0:
        return 0
    if max_s <= min_s:
        return min_s
    seed = f"{int(account_id)}:{str(last_sent_iso or '').strip()}".encode("utf-8")
    val = int.from_bytes(hashlib.sha256(seed).digest()[:8], "big") % (max_s - min_s + 1)
    return min_s + val


async def _maybe_auto_heal_expired_spambot_accounts(
    conn,
    gateway,
    *,
    now_dt: datetime | None = None,
) -> list[int]:
    """Sweep connected frozen TG accounts and clear expired @SpamBot limits."""
    if conn is None or gateway is None or not hasattr(gateway, "probe_spambot"):
        return []
    eff_now = now_dt if isinstance(now_dt, datetime) else _parse_iso_dt(utc_now())
    if eff_now is None:
        eff_now = datetime.now(timezone.utc)
    elif eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)

    frozen_rows = conn.execute(
        """
        SELECT id, session_path, last_error
        FROM accounts
        WHERE lower(COALESCE(provider, 'telegram')) = 'telegram'
          AND lower(COALESCE(status, '')) = 'connected'
          AND lower(COALESCE(health, '')) = 'frozen'
        ORDER BY id ASC
        """
    ).fetchall()
    healed: list[int] = []
    for row in frozen_rows:
        aid = int(row["id"])
        sess_path = str(row["session_path"] or "").strip()
        last_err = str(row["last_error"] or "")
        if not sess_path or sess_path.startswith("data/sessions/demo"):
            continue
        err_details = parse_spambot_details(last_err, now_utc=eff_now)
        active_cd = get_account_cooldown_until(conn, aid, now_dt=eff_now)
        if not err_details["is_expired_limit"] and not (
            active_cd is None and _is_spambot_restriction_error(last_err)
        ):
            continue

        if not _should_probe_frozen_spambot(
            conn, aid, sess_path, last_err, eff_now=eff_now
        ):
            continue

        set_spambot_last_probe_ts(conn, aid, eff_now.timestamp())
        try:
            sb_res = await _call_probe_spambot(gateway, sess_path, now_utc=eff_now)
        except Exception as sb_exc:
            logger.debug("Auto-heal @SpamBot probe skipped for acc=%s: %s", aid, sb_exc)
            _SPAMBOT_PROBE_CACHE[_spambot_cache_key(conn, aid, sess_path)] = (
                time.monotonic() - (_SPAMBOT_WARM_RECHECK_SEC - _SPAMBOT_UNKNOWN_COOLDOWN_SEC),
                {"ok": False, "limited": None},
            )
            set_spambot_probe_backoff_until(
                conn, aid, eff_now.timestamp() + _SPAMBOT_UNKNOWN_COOLDOWN_SEC
            )
            continue

        _apply_frozen_spambot_probe_outcome(
            conn, aid, sess_path, sb_res, eff_now=eff_now
        )
        if sb_res.get("limited") is False and sb_res.get("ok") is not False:
            healed.append(aid)
    return healed


def _resolve_and_hydrate_ro_preflight_session(conn, gateway) -> str | None:
    if gateway is None:
        return None
    from app.runtime_config import is_vps_runtime

    env_ro = str(os.environ.get("OUTREACH_RO_CHECKER_SESSION") or "").strip()
    if env_ro:
        ro_path_str = env_ro
    elif is_vps_runtime():
        ro_path_str = _DEFAULT_VPS_RO_PREFLIGHT_SESSION
    else:
        return None

    has_telethon_hydration = hasattr(gateway, "set_session_string")
    if has_telethon_hydration:
        ro_file = Path(ro_path_str)
        if not ro_file.is_file():
            return None
        from app.telegram_gateway import (
            build_nodemaven_proxy_url,
            deterministic_device_profile,
            extract_string_session_from_sqlite,
        )

        cached_ss = (
            gateway.get_session_string(ro_path_str)
            if hasattr(gateway, "get_session_string")
            else None
        )
        if not cached_ss:
            extracted = extract_string_session_from_sqlite(ro_file)
            if not extracted:
                logger.warning("RO preflight session %s has no valid StringSession", ro_path_str)
                return None
            gateway.set_session_string(ro_path_str, extracted)
        proxies_map = getattr(gateway, "_proxies", None)
        if hasattr(gateway, "set_proxy") and (
            not isinstance(proxies_map, dict) or not proxies_map.get(ro_path_str)
        ):
            nm_url = build_nodemaven_proxy_url(
                account_key="outreach_ro_checker",
                preset="auto",
                conn=conn,
            )
            if nm_url:
                gateway.set_proxy(ro_path_str, nm_url)
        if hasattr(gateway, "set_device_profile"):
            gateway.set_device_profile(ro_path_str, **deterministic_device_profile(9001))
    return ro_path_str


_SOURCE_OUTCOMES = frozenset({"sent", "replied", "rejected_or_blocked", "spambot_hit"})


def _normalize_source_key(value: str | None) -> str:
    return str(value or "").strip().lstrip("@").casefold()


def _extract_recipient_source(rec: dict | None) -> str | None:
    if not isinstance(rec, dict):
        return None
    extra = _extract_extra_fields(rec)
    lower_extra = {str(k).strip().lower(): str(v or "").strip() for k, v in extra.items()}
    for field_name in ("source_chat", "group", "source"):
        val = lower_extra.get(field_name) or str(rec.get(field_name) or "").strip()
        if val:
            return val
    return None


def get_quarantined_sources(conn) -> list[str]:
    raw = _get_kv(conn, "quarantined_leadgen_sources", "[]")
    try:
        parsed = json.loads(raw or "[]")
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x or "").strip()]
    except Exception:
        pass
    return []


def _is_recipient_source_quarantined(conn, rec: dict | None) -> bool:
    src = _extract_recipient_source(rec)
    if not src:
        return False
    quarantined = get_quarantined_sources(conn)
    if not quarantined:
        return False
    norm_src = _normalize_source_key(src)
    return any(
        q == src or (norm_src and _normalize_source_key(q) == norm_src)
        for q in quarantined
    )


def record_source_send_outcome(conn, rec: dict, *, outcome: str) -> dict | None:
    if outcome not in _SOURCE_OUTCOMES:
        raise ValueError(f"Unsupported source send outcome: {outcome}")
    if conn is None:
        return None
    src = _extract_recipient_source(rec)
    if not src:
        return None

    raw_stats = _get_kv(conn, "source_reputation_stats", "{}")
    try:
        stats = json.loads(raw_stats or "{}")
        if not isinstance(stats, dict):
            stats = {}
    except Exception:
        stats = {}

    matched_key = src
    norm_src = _normalize_source_key(src)
    for existing_k in stats.keys():
        if existing_k == src or (norm_src and _normalize_source_key(existing_k) == norm_src):
            matched_key = existing_k
            break

    entry_raw = stats.get(matched_key)
    entry = dict(entry_raw) if isinstance(entry_raw, dict) else {}
    attempts = int(entry.get("attempts") or 0)
    sent_cnt = int(entry.get("sent") or 0)
    replied_cnt = int(entry.get("replied") or 0)
    rejected_cnt = int(entry.get("rejected_or_blocked") or 0)
    spambot_cnt = int(entry.get("spambot_hits") or 0)

    if outcome == "sent":
        attempts += 1
        sent_cnt += 1
    elif outcome == "rejected_or_blocked":
        attempts += 1
        rejected_cnt += 1
    elif outcome == "spambot_hit":
        attempts += 1
        spambot_cnt += 1
    elif outcome == "replied":
        replied_cnt += 1

    should_quarantine = bool(
        attempts >= 15
        and replied_cnt == 0
        and (spambot_cnt >= 2 or (rejected_cnt / max(1, attempts)) >= 0.60)
    )
    updated_entry = {
        "attempts": attempts,
        "sent": sent_cnt,
        "replied": replied_cnt,
        "rejected_or_blocked": rejected_cnt,
        "spambot_hits": spambot_cnt,
        "quarantined": bool(entry.get("quarantined")) or should_quarantine,
        "updated_at": utc_now(),
    }
    stats[matched_key] = updated_entry
    _set_kv(conn, "source_reputation_stats", json.dumps(stats, ensure_ascii=False))

    if should_quarantine:
        quarantined = get_quarantined_sources(conn)
        if not any(
            q == src or (norm_src and _normalize_source_key(q) == norm_src)
            for q in quarantined
        ):
            quarantined.append(src)
            _set_kv(
                conn,
                "quarantined_leadgen_sources",
                json.dumps(quarantined, ensure_ascii=False),
            )
    conn.commit()
    return updated_entry


def _least_loaded_account_key(st: dict) -> tuple[float, int, int]:
    lim = max(1, int(st.get("daily_limit") or 1))
    sent = int(st.get("sent_today") or 0)
    return (sent / lim, sent, int(st["id"]))


def _is_invalid_recipient_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    cause = getattr(exc, "__cause__", None)
    blob = (
        f"{exc.__class__.__name__} "
        f"{cause.__class__.__name__ if cause is not None else ''} "
        f"{cause or ''} {exc}"
    ).casefold()
    return any(
        marker in blob
        for marker in (
            "no user has ",
            "nobody is using this username",
            "usernameinvalid",
            "usernamenotoccupied",
            "cannot find any entity corresponding to",
            "the specified user was deleted",
            "input user deactivated",
            "user_is_blocked",
            "userisblocked",
            "userprivacyrestricted",
            "chatwriteforbidden",
            "allow_payment_required",
            "payment_required",
            "не найден в telegram",
            "не зарегистрирован в whatsapp",
            "некорректный номер получателя whatsapp",
        )
    )


def _followup_reserve_cap(daily_limit: int) -> int:
    lim = max(0, int(daily_limit or 0))
    if lim <= 1:
        return lim
    return max(1, lim // 2)


def _cleanup_empty_step0_dialog(conn, step_idx: int, dialog: dict | None) -> None:
    dlg_id = safe_int(dialog.get("id")) if isinstance(dialog, dict) else None
    if step_idx != 0 or dlg_id is None or dialog.get("last_message_at"):
        return
    msg_cnt = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE dialog_id = ?",
        (dlg_id,),
    ).fetchone()[0]
    if int(msg_cnt or 0) == 0:
        conn.execute("UPDATE leads SET dialog_id = NULL WHERE dialog_id = ?", (dlg_id,))
        conn.execute("DELETE FROM dialogs WHERE id = ?", (dlg_id,))


def _is_spambot_or_peerflood_error(exc: Exception) -> bool:
    cause = getattr(exc, "__cause__", None)
    raw = (
        f"{exc.__class__.__name__} "
        f"{cause.__class__.__name__ if cause is not None else ''} "
        f"{cause or ''} {exc}"
    )
    return _is_spambot_restriction_error(raw)


def _is_wa_463_or_cooldown_error(exc: Exception) -> bool:
    blob = f"{exc.__class__.__name__} {exc or ''}".casefold()
    return any(
        marker in blob
        for marker in (
            "whatsappprotocol463error",
            "wa error 463",
            "error 463",
            "timelock",
            "time_lock",
            "time-lock",
            "аккаунт whatsapp на cooldown",
            "wa_reply_ratio_breaker",
        )
    )


def _classify_outreach_send_error(exc: Exception) -> tuple[str, str]:
    text = str(exc or "").strip()
    blob = f"{exc.__class__.__name__} {text}".casefold()
    if _is_wa_463_or_cooldown_error(exc):
        return ("account_dead", "frozen")
    if any(
        marker in blob
        for marker in (
            "peerflood",
            "peer_flood",
            "frozen",
            "spambot",
            "spam-reported",
            "cannot message non-contacts",
            "peerspam",
            "limited until",
            "account is now limited",
            "while the account is limited",
            "moderators have confirmed",
            "ограничен до",
            "временно ограничен",
            "аккаунт whatsapp ограничен",
        )
    ):
        return ("account_dead", "frozen")
    if (
        "userdeactivatedban" in blob
        or "phonenumberbanned" in blob
        or "аккаунт whatsapp заблокирован" in blob
    ):
        return ("account_dead", "banned")
    if any(
        marker in blob
        for marker in (
            "invokewithlayer",
            "connectionlayerinvalid",
            "authorization key",
            "two different ip addresses",
            "auth_key",
            "authkey",
            "authkeyunregistered",
            "sessionrevoked",
            "session_revoked",
            "unauthorized",
            "userdeactivated",
            "сессия не авторизована",
            "сессия сброшена",
            "сессия whatsapp не авторизована",
            "сессия whatsapp недействительна",
            "сессия whatsapp ожидает сопряжения",
            "сессия whatsapp разлогинена",
            "loggedout",
        )
    ):
        return ("account_dead", "unauthorized")
    if any(
        marker in blob
        for marker in (
            "floodwait",
            "a wait of ",
            "too many requests",
            "peerflood",
            "нет связи",
            "timedout",
            "timed out",
            "timeout",
            "connectionerror",
            "connection reset",
            "socks",
            "proxy",
            "не удалось подключиться к whatsapp",
            "не удалось проверить номера в whatsapp",
            "движок whatsapp (neonize) не установлен",
            "не удалось применить прокси",
            "websocket",
            "streamreplaced",
        )
    ):
        return ("account_transient", "offline")
    return ("recipient_error", "active")


def _build_campaign_dialog_lookup(conn) -> dict:
    dlg_cols = _table_columns_set(conn, "dialogs")
    read_outbox_select = (
        "COALESCE(d.read_outbox_max_id, 0) AS read_outbox_max_id"
        if "read_outbox_max_id" in dlg_cols
        else "0 AS read_outbox_max_id"
    )
    max_out_tg_by_dlg: dict[int, int] = {}
    last_out_text_by_dlg: dict[int, str] = {}
    for mrow in conn.execute(
        """
        SELECT dialog_id, text, COALESCE(telegram_message_id, 0) AS tg_mid
        FROM messages
        WHERE direction = 'out'
        ORDER BY sent_at DESC, id DESC
        """
    ).fetchall():
        did = mrow["dialog_id"]
        if did is None:
            continue
        did_int = int(did)
        tg_mid = int(mrow["tg_mid"] or 0)
        if tg_mid > max_out_tg_by_dlg.get(did_int, 0):
            max_out_tg_by_dlg[did_int] = tg_mid
        if did_int not in last_out_text_by_dlg and mrow["text"]:
            last_out_text_by_dlg[did_int] = str(mrow["text"])

    out_by_lead_id: dict[int, str] = {}
    out_by_peer_id: dict[int, str] = {}
    out_by_uname: dict[str, str] = {}
    out_by_phone: dict[str, str] = {}
    read_by_lead_id: dict[int, bool] = {}
    read_by_peer_id: dict[int, bool] = {}
    read_by_uname: dict[str, bool] = {}
    read_by_phone: dict[str, bool] = {}
    dlg_acc_by_lead_id: dict[int, int] = {}
    dlg_acc_by_peer_id: dict[int, int] = {}
    dlg_acc_by_uname: dict[str, int] = {}
    dlg_acc_by_phone: dict[str, int] = {}
    for drow in conn.execute(
        f"""
        SELECT d.id, d.account_id, d.lead_id, d.peer_id, lower(d.username) AS uname, d.phone,
               COALESCE(d.last_from_peer, 0) AS last_from_peer,
               {read_outbox_select}
        FROM dialogs d
        WHERE d.peer_type = 'user'
        ORDER BY d.last_message_at DESC, d.id DESC
        """
    ).fetchall():
        d_id = safe_int(drow["id"])
        d_acc_id = safe_int(drow["account_id"])
        d_lid = safe_int(drow["lead_id"])
        d_pid = safe_int(drow["peer_id"])
        d_uname_raw = str(drow["uname"]).strip().lower() if drow["uname"] else ""
        d_uname = d_uname_raw.lstrip("@")
        d_phone = str(drow["phone"]).strip() if drow["phone"] else ""

        if d_acc_id is not None:
            if d_lid is not None:
                dlg_acc_by_lead_id.setdefault(d_lid, d_acc_id)
            if d_pid is not None:
                dlg_acc_by_peer_id.setdefault(d_pid, d_acc_id)
            if d_uname:
                dlg_acc_by_uname.setdefault(d_uname, d_acc_id)
            if d_phone:
                dlg_acc_by_phone.setdefault(d_phone, d_acc_id)

        outbox_max = int(drow["read_outbox_max_id"] or 0)
        max_out_tg = max_out_tg_by_dlg.get(d_id, 0) if d_id is not None else 0
        dlg_is_read = bool(
            int(drow["last_from_peer"] or 0) == 1
            or (outbox_max > 0 and max_out_tg > 0 and max_out_tg <= outbox_max)
        )
        if d_lid is not None:
            read_by_lead_id.setdefault(d_lid, dlg_is_read)
        if d_pid is not None:
            read_by_peer_id.setdefault(d_pid, dlg_is_read)
        if d_uname:
            read_by_uname.setdefault(d_uname, dlg_is_read)
        if d_phone:
            read_by_phone.setdefault(d_phone, dlg_is_read)

        txt = last_out_text_by_dlg.get(d_id) if d_id is not None else None
        if not txt:
            continue
        if d_lid is not None:
            out_by_lead_id.setdefault(d_lid, txt)
        if d_pid is not None:
            out_by_peer_id.setdefault(d_pid, txt)
        if d_uname_raw:
            out_by_uname.setdefault(d_uname_raw, txt)
        if d_phone:
            out_by_phone.setdefault(d_phone, txt)

    return {
        "out_by_lead_id": out_by_lead_id,
        "out_by_peer_id": out_by_peer_id,
        "out_by_uname": out_by_uname,
        "out_by_phone": out_by_phone,
        "read_by_lead_id": read_by_lead_id,
        "read_by_peer_id": read_by_peer_id,
        "read_by_uname": read_by_uname,
        "read_by_phone": read_by_phone,
        "dlg_acc_by_lead_id": dlg_acc_by_lead_id,
        "dlg_acc_by_peer_id": dlg_acc_by_peer_id,
        "dlg_acc_by_uname": dlg_acc_by_uname,
        "dlg_acc_by_phone": dlg_acc_by_phone,
    }


def get_campaign(
    conn,
    campaign_id: int,
    *,
    include_recipients: bool = True,
    _shared_dialog_lookup: dict | None = None,
    _skip_reply_sync: bool = False,
) -> dict:
    row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if row is None:
        raise LookupError("campaign")
    camp = as_dict(row)
    if not camp:
        raise LookupError("campaign")
    account_ids = _parse_account_ids(camp.get("account_id"), camp.get("account_ids_json"))
    if include_recipients and not _skip_reply_sync:
        _sync_campaign_replies(conn, campaign_id, account_ids[0] if len(account_ids) == 1 else None)

    accounts_list = []
    acc_meta_map: dict[int, dict[str, str | None]] = {}

    def _resolve_acc_meta(aid: int | None) -> dict[str, str | None]:
        if aid is None:
            return {"name": None, "username": None}
        aid_int = int(aid)
        if aid_int in acc_meta_map:
            return acc_meta_map[aid_int]
        try:
            ap = public_account(load_account(conn, aid_int))
        except LookupError:
            meta = {"name": None, "username": None}
            acc_meta_map[aid_int] = meta
            return meta
        meta = {
            "name": (
                ap.get("telegram_name")
                or ap.get("telegram_username")
                or ap.get("phone")
                or f"Аккаунт #{aid_int}"
            ),
            "username": _clean_handle(ap.get("telegram_username")),
        }
        acc_meta_map[aid_int] = meta
        return meta

    for aid in account_ids:
        try:
            acc_pub = public_account(load_account(conn, aid))
            accounts_list.append(acc_pub)
            acc_meta_map[int(aid)] = {
                "name": (
                    acc_pub.get("telegram_name")
                    or acc_pub.get("telegram_username")
                    or acc_pub.get("phone")
                    or f"Аккаунт #{aid}"
                ),
                "username": _clean_handle(acc_pub.get("telegram_username")),
            }
        except LookupError:
            continue

    steps_rows = conn.execute(
        "SELECT * FROM campaign_steps WHERE campaign_id = ? ORDER BY step_order",
        (campaign_id,),
    ).fetchall()
    steps = [s for s in (as_dict(s) for s in steps_rows) if s]
    camp_is_wa = is_whatsapp_campaign({"name": camp.get("name"), "accounts": accounts_list})
    if camp_is_wa:
        for s_item in steps:
            if int(s_item.get("step_order") or 0) == 3:
                s_item["image_url"] = None

    seen_csv_headers: list[str] = []
    seen_csv_headers_set: set[str] = set()
    try:
        stored_headers = json.loads(camp.get("csv_headers_json") or "[]")
        if isinstance(stored_headers, list):
            for h in stored_headers:
                hs = str(h or "").strip()
                if hs and hs not in seen_csv_headers_set:
                    seen_csv_headers_set.add(hs)
                    seen_csv_headers.append(hs)
    except Exception:
        pass

    today = utc_today()
    recipients: list[dict] = []
    if not include_recipients:
        agg = conn.execute(
            """
            SELECT
                COUNT(*) AS total_recipients,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_count,
                SUM(CASE WHEN status = 'in_progress' THEN 1 ELSE 0 END) AS in_progress_count,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_count,
                SUM(CASE WHEN status = 'replied' THEN 1 ELSE 0 END) AS replied_count,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                SUM(CASE WHEN last_sent_at LIKE ? THEN 1 ELSE 0 END) AS sent_today
            FROM campaign_recipients
            WHERE campaign_id = ?
            """,
            (f"{today}%", campaign_id),
        ).fetchone()
        total_recipients = int((agg["total_recipients"] if agg else 0) or 0)
        pending_count = int((agg["pending_count"] if agg else 0) or 0)
        in_progress_count = int((agg["in_progress_count"] if agg else 0) or 0)
        completed_count = int((agg["completed_count"] if agg else 0) or 0)
        replied_count = int((agg["replied_count"] if agg else 0) or 0)
        failed_count = int((agg["failed_count"] if agg else 0) or 0)
        sent_today = int((agg["sent_today"] if agg else 0) or 0)
    else:
        lead_cols = _table_columns_set(conn, "leads")
        extra_lead_select = ""
        if "segment" in lead_cols:
            extra_lead_select += ", l.segment AS lead_segment"
        if "language" in lead_cols:
            extra_lead_select += ", l.language AS lead_language"
        if "pool_usd" in lead_cols:
            extra_lead_select += ", l.pool_usd AS lead_pool_usd"
        if "company_domain" in lead_cols:
            extra_lead_select += ", l.company_domain AS lead_company_domain"
        rec_rows = conn.execute(
            f"""
            SELECT cr.*, l.niche AS lead_niche{extra_lead_select}
            FROM campaign_recipients cr
            LEFT JOIN leads l ON l.id = cr.lead_id
            WHERE cr.campaign_id = ?
            ORDER BY cr.id
            """,
            (campaign_id,),
        ).fetchall()
        now_iso = utc_now()

        dlg_lookup = _shared_dialog_lookup if _shared_dialog_lookup is not None else _build_campaign_dialog_lookup(conn)
        out_by_lead_id = dlg_lookup["out_by_lead_id"]
        out_by_peer_id = dlg_lookup["out_by_peer_id"]
        out_by_uname = dlg_lookup["out_by_uname"]
        out_by_phone = dlg_lookup["out_by_phone"]
        read_by_lead_id = dlg_lookup["read_by_lead_id"]
        read_by_peer_id = dlg_lookup["read_by_peer_id"]
        read_by_uname = dlg_lookup["read_by_uname"]
        read_by_phone = dlg_lookup["read_by_phone"]
        dlg_acc_by_lead_id = dlg_lookup["dlg_acc_by_lead_id"]
        dlg_acc_by_peer_id = dlg_lookup["dlg_acc_by_peer_id"]
        dlg_acc_by_uname = dlg_lookup["dlg_acc_by_uname"]
        dlg_acc_by_phone = dlg_lookup["dlg_acc_by_phone"]

        for r in rec_rows:
            rd = as_dict(r)
            if not rd:
                continue
            extra_fields = _extract_extra_fields(rd)
            rd["extra_fields"] = extra_fields
            for hk in extra_fields.keys():
                hks = str(hk or "").strip()
                if hks and hks not in seen_csv_headers_set:
                    seen_csv_headers_set.add(hks)
                    seen_csv_headers.append(hks)
            cur_step = safe_int(rd.get("current_step"), 0) or 0
            status = rd.get("status")
            rec_status_low = str(status or "").strip().lower()
            rec_lid = safe_int(rd.get("lead_id"))
            rec_tuid = safe_int(rd.get("telegram_user_id"))
            rec_uname_norm = str(rd.get("username") or "").strip().lower().lstrip("@")
            rec_phone_norm = str(rd.get("phone") or "").strip()

            sent_id_int = safe_int(rd.get("sent_account_id"))
            assigned_id_int = sent_id_int or safe_int(rd.get("assigned_account_id"))
            effective_sent_id = sent_id_int
            if assigned_id_int is None and (
                cur_step >= 1
                or bool(rd.get("last_sent_at"))
                or rec_status_low in ("in_progress", "completed", "replied")
            ):
                dlg_acc_id = None
                if rec_lid is not None:
                    dlg_acc_id = dlg_acc_by_lead_id.get(rec_lid)
                if dlg_acc_id is None and rec_tuid is not None:
                    dlg_acc_id = dlg_acc_by_peer_id.get(rec_tuid)
                if dlg_acc_id is None and rec_uname_norm:
                    dlg_acc_id = dlg_acc_by_uname.get(rec_uname_norm)
                if dlg_acc_id is None and rec_phone_norm:
                    dlg_acc_id = dlg_acc_by_phone.get(rec_phone_norm)
                if dlg_acc_id is not None:
                    assigned_id_int = dlg_acc_id
                    effective_sent_id = dlg_acc_id

            rd["error"] = rd.get("error_text")
            assigned_meta = _resolve_acc_meta(assigned_id_int)
            sent_meta = _resolve_acc_meta(effective_sent_id)
            rd["assigned_account_name"] = assigned_meta["name"]
            rd["assigned_account_username"] = assigned_meta["username"]
            rd["sent_account_username"] = sent_meta["username"]
            rd["sent_account_name"] = sent_meta["name"]

            last_sent_at = rd.get("last_sent_at")
            if status in ("pending", "in_progress") and cur_step < len(steps):
                rd["next_step_order"] = cur_step + 1
                next_delay = safe_int(steps[cur_step].get("delay_hours"), 0) or 0
                rd["next_delay_hours"] = next_delay
            else:
                rd["next_step_order"] = None
                rd["next_delay_hours"] = None

            if status == "in_progress" and last_sent_at and cur_step < len(steps):
                next_delay = safe_int(steps[cur_step].get("delay_hours"), 0) or 0
                if next_delay > 0:
                    rd["next_followup_at"] = _add_hours_iso(last_sent_at, next_delay)
                else:
                    rd["next_followup_at"] = last_sent_at
            else:
                rd["next_followup_at"] = None

            if status == "pending":
                rd["followup_due"] = True
            elif status == "in_progress" and rd.get("next_followup_at"):
                rd["followup_due"] = str(rd["next_followup_at"]) <= now_iso
            else:
                rd["followup_due"] = False

            # Compute last_sent_text from messages or rendered step
            last_sent_text = None
            rec_lid = safe_int(rd.get("lead_id"))
            if rec_lid is not None:
                last_sent_text = out_by_lead_id.get(rec_lid)
            rec_tuid = safe_int(rd.get("telegram_user_id"))
            if not last_sent_text and rec_tuid is not None:
                last_sent_text = out_by_peer_id.get(rec_tuid)
            if not last_sent_text and rd.get("username"):
                last_sent_text = out_by_uname.get(str(rd["username"]).strip().lower())
            if not last_sent_text and rd.get("phone"):
                last_sent_text = out_by_phone.get(str(rd["phone"]).strip())
            if last_sent_text is None and cur_step >= 1 and cur_step - 1 < len(steps):
                prev_idx = cur_step - 1
                prev_step_ctx = _attach_campaign_meta_to_step(
                    steps[prev_idx],
                    camp,
                    provider="whatsapp" if camp_is_wa else None,
                )
                last_sent_text = _render_step_text(
                    prev_step_ctx, prev_idx, rd, campaign_name=camp.get("name")
                )
            rd["last_sent_text"] = last_sent_text

            matched_dialog_is_read: bool | None = None
            if rec_lid is not None and rec_lid in read_by_lead_id:
                matched_dialog_is_read = read_by_lead_id[rec_lid]
            if matched_dialog_is_read is None and rec_tuid is not None and rec_tuid in read_by_peer_id:
                matched_dialog_is_read = read_by_peer_id[rec_tuid]
            rec_uname_norm = str(rd.get("username") or "").strip().lower().lstrip("@")
            if matched_dialog_is_read is None and rec_uname_norm and rec_uname_norm in read_by_uname:
                matched_dialog_is_read = read_by_uname[rec_uname_norm]
            rec_phone_norm = str(rd.get("phone") or "").strip()
            if matched_dialog_is_read is None and rec_phone_norm and rec_phone_norm in read_by_phone:
                matched_dialog_is_read = read_by_phone[rec_phone_norm]
            rd["is_read"] = bool(
                str(rd.get("read_at") or "").strip()
                or str(rd.get("status") or "").strip().lower() == "replied"
                or bool(matched_dialog_is_read)
            )

            recipients.append(rd)

        total_recipients = len(recipients)
        pending_count = sum(1 for r in recipients if r["status"] == "pending")
        in_progress_count = sum(1 for r in recipients if r["status"] == "in_progress")
        completed_count = sum(1 for r in recipients if r["status"] == "completed")
        replied_count = sum(1 for r in recipients if r["status"] == "replied")
        failed_count = sum(1 for r in recipients if r["status"] == "failed")
        sent_today = sum(
            1
            for r in recipients
            if (r.get("last_sent_at") or "").startswith(today)
        )

    try:
        raw_sources = json.loads(camp.get("leadgen_sources_json") or "[]")
        leadgen_sources = [str(s).strip() for s in raw_sources if str(s or "").strip()] if isinstance(raw_sources, list) else []
    except Exception:
        leadgen_sources = []

    camp_name_low = str(camp.get("name") or "").lower()
    raw_lg_enabled = safe_int(camp.get("leadgen_enabled"))
    if raw_lg_enabled is not None and raw_lg_enabled != 0:
        leadgen_enabled = True
    elif raw_lg_enabled == 0 and ("leadgen" in camp_name_low or "ваканс" in camp_name_low) and not camp.get("leadgen_sources_json"):
        leadgen_enabled = True
    else:
        leadgen_enabled = bool(raw_lg_enabled or 0)

    raw_lg_quota = safe_int(camp.get("leadgen_daily_quota"))
    leadgen_daily_quota = raw_lg_quota if raw_lg_quota is not None else 20

    camp["account_ids"] = account_ids
    camp["accounts"] = accounts_list
    camp["steps"] = steps
    camp["recipients"] = recipients
    camp["csv_headers"] = seen_csv_headers
    camp["total_recipients"] = total_recipients
    camp["pending_count"] = pending_count
    camp["in_progress_count"] = in_progress_count
    camp["completed_count"] = completed_count
    camp["replied_count"] = replied_count
    camp["failed_count"] = failed_count
    camp["sent_today"] = sent_today
    camp["leadgen_enabled"] = leadgen_enabled
    camp["leadgen_daily_quota"] = leadgen_daily_quota
    camp["leadgen_sources"] = leadgen_sources
    return camp


def list_campaigns(conn, *, include_recipients: bool = True) -> list:
    rows = conn.execute("SELECT id, account_id, account_ids_json FROM campaigns ORDER BY id DESC").fetchall()
    out = []
    if include_recipients and rows:
        if not getattr(conn, "_is_readonly_conn", False):
            try:
                dialogs_idx = _build_recipient_dialogs_index(conn)
                for row in rows:
                    cid = safe_int(row["id"]) if row is not None else None
                    if cid is None:
                        continue
                    acc_ids = _parse_account_ids(row["account_id"], row["account_ids_json"])
                    _sync_campaign_replies(
                        conn,
                        cid,
                        acc_ids[0] if len(acc_ids) == 1 else None,
                        dialogs_index=dialogs_idx,
                    )
            except Exception:
                pass
        shared_lookup = _build_campaign_dialog_lookup(conn)
        for row in rows:
            cid = safe_int(row["id"]) if row is not None else None
            if cid is None:
                continue
            try:
                out.append(
                    get_campaign(
                        conn,
                        cid,
                        include_recipients=True,
                        _shared_dialog_lookup=shared_lookup,
                        _skip_reply_sync=True,
                    )
                )
            except LookupError:
                continue
        return out
    for row in rows:
        cid = safe_int(row["id"]) if row is not None else None
        if cid is None:
            continue
        try:
            out.append(get_campaign(conn, cid, include_recipients=include_recipients))
        except LookupError:
            continue
    return out


_DEFAULT_BOILERPLATE_TEMPLATES = frozenset(
    {
        "привет, {name}! пишу по поводу сотрудничества.",
        "привет, {name}!",
        "привет, {name}! увидел ваш проект {company}, хотел предложить короткий обмен опытом по росту продаж в telegram.",
        "{name}, возвращаюсь к письму по {company}. будет удобно созвониться на 10 минут на этой неделе?",
        "{name}, пишу финальный раз: дайте знать, если тема актуальна для {company}.",
        "{name}, возвращаюсь к вопросу выше — актуально обсудить?",
    }
)


def _parse_custom_step_templates_safe(raw: Any) -> dict[str, Any]:
    """Safely decode campaigns.custom_step_templates_json into a dict."""
    if not raw:
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
            return dict(loaded) if isinstance(loaded, dict) else {}
        except (ValueError, TypeError) as exc:
            logger.debug("Invalid custom_step_templates_json ignored: %s", exc)
            return {}
    return {}


def _extract_custom_step_override(
    custom: Mapping[str, Any],
    step_order: int,
) -> tuple[str | None, int | None, str | None]:
    """Extract (template_text, delay_hours, image_url) override for 1-based step_order."""
    if not custom:
        return None, None, None
    try:
        from leadgen.outreach_copy import _extract_step_override as _copy_extract_step_override

        return _copy_extract_step_override(custom, step_order)
    except ImportError:
        pass
    key_map = {
        1: ("step1", "step1_text", "step1_template", "first_touch", "1"),
        2: ("step2", "step2_text", "step2_template", "followup_1", "2"),
        3: ("step3", "step3_text", "step3_template", "followup_2", "3"),
    }
    text_ov: str | None = None
    delay_ov: int | None = None
    img_ov: str | None = None
    for key in key_map.get(step_order, ()):
        if key in custom and custom[key] is not None:
            val = custom[key]
            if isinstance(val, Mapping):
                if "template_text" in val or "text" in val:
                    text_ov = str(val.get("template_text") if "template_text" in val else val.get("text") or "")
                if val.get("delay_hours") is not None:
                    delay_ov = max(0, int(val["delay_hours"]))
                if "image_url" in val:
                    img_ov = str(val.get("image_url") or "").strip() or None
            else:
                text_ov = str(val)
            break
    return text_ov, delay_ov, img_ov


def _attach_campaign_meta_to_step(
    step: Mapping[str, Any] | dict,
    camp: Mapping[str, Any] | dict | None,
    *,
    provider: str | None = None,
) -> dict[str, Any]:
    """Attach campaign metadata to a shallow step copy without changing _render_step_text signature."""
    out = dict(step)
    if not isinstance(camp, Mapping):
        return out
    eff_provider = provider
    if not eff_provider:
        eff_provider = "whatsapp" if is_whatsapp_campaign(camp) else "telegram"
    out["_campaign_meta"] = {
        "segment": camp.get("segment") or "b2b",
        "language": camp.get("language") or "en",
        "copy_profile": camp.get("copy_profile") or "default",
        "custom_step_templates_json": camp.get("custom_step_templates_json"),
        "provider": eff_provider,
    }
    return out


def resolve_step_image_url(
    step: Mapping[str, Any] | dict,
    step_idx: int,
    *,
    camp: Mapping[str, Any] | dict | None = None,
    provider: str | None = None,
) -> str | None:
    """Resolve step image URL; WhatsApp Step 3 NEVER attaches meme or image."""
    meta = step.get("_campaign_meta") if isinstance(step.get("_campaign_meta"), Mapping) else {}
    eff_provider = (
        provider
        or (meta.get("provider") if meta else None)
        or ("whatsapp" if is_whatsapp_campaign(camp) else "telegram")
    )
    is_wa = str(eff_provider or "").strip().lower() in ("whatsapp", "wa")
    step_num = int(step.get("step_order") or (step_idx + 1))
    if is_wa and (step_idx == 2 or step_num == 3):
        return None
    custom = _parse_custom_step_templates_safe(
        (camp.get("custom_step_templates_json") if isinstance(camp, Mapping) else None)
        or (meta.get("custom_step_templates_json") if meta else None)
    )
    _, _, ov_img = _extract_custom_step_override(custom, step_num)
    if ov_img:
        return ov_img
    if step_idx == 2 or step_num == 3:
        top_img = str(custom.get("step3_image_url") or custom.get("image_url") or "").strip()
        if top_img:
            return top_img
    raw_img = str(step.get("image_url") or "").strip()
    return raw_img or None


def _build_enriched_recipient_ctx(
    rec: Mapping[str, Any] | dict,
    custom: Mapping[str, Any],
) -> dict[str, Any]:
    rec_ctx = dict(rec)
    showcase = str(
        custom.get("showcase_url")
        or rec_ctx.get("showcase_url")
        or "https://tmxfy.github.io/"
    ).strip()
    rec_ctx["showcase_url"] = showcase
    pool_raw = rec_ctx.get("pool_usd") if rec_ctx.get("pool_usd") is not None else rec_ctx.get("lead_pool_usd")
    if pool_raw is not None:
        rec_ctx["pool_usd"] = pool_raw
        try:
            pool_int = int(float(str(pool_raw).replace("$", "").replace(",", "").strip()))
            rec_ctx.setdefault("pool", f"${pool_int:,}")
        except (ValueError, TypeError):
            rec_ctx.setdefault("pool", str(pool_raw))
    raw_name = str(rec_ctx.get("name") or "").strip()
    if raw_name and not rec_ctx.get("first_name"):
        rec_ctx["first_name"] = raw_name.split()[0]
    if not rec_ctx.get("brand"):
        rec_ctx["brand"] = str(rec_ctx.get("company") or "").strip()
    if not rec_ctx.get("role"):
        rec_ctx["role"] = str(rec_ctx.get("their_angle") or rec_ctx.get("company") or "").strip()
    return rec_ctx


def resolve_step_delivery_payload(
    step: Mapping[str, Any] | dict,
    step_idx: int,
    rec: Mapping[str, Any] | dict,
    *,
    camp: Mapping[str, Any] | dict | None = None,
    campaign_name: str | None = None,
    provider: str | None = None,
) -> tuple[str, str | None]:
    """Resolve rendered (text, image_url) honoring custom_step_templates_json, copy_profile, language, and WA meme ban."""
    step_ctx = _attach_campaign_meta_to_step(step, camp, provider=provider) if camp is not None else dict(step)
    cname = campaign_name if campaign_name is not None else (camp.get("name") if isinstance(camp, Mapping) else None)
    text = _render_step_text(step_ctx, step_idx, dict(rec), campaign_name=cname)
    image_url = resolve_step_image_url(step_ctx, step_idx, camp=camp, provider=provider)
    return text, image_url


def _render_step_text(
    step: dict,
    step_idx: int,
    rec: dict,
    *,
    campaign_name: str | None = None,
) -> str:
    meta = step.get("_campaign_meta") if isinstance(step.get("_campaign_meta"), Mapping) else {}
    custom = _parse_custom_step_templates_safe(
        meta.get("custom_step_templates_json") or rec.get("custom_step_templates_json")
    )
    rec_ctx = _build_enriched_recipient_ctx(rec, custom) if custom or rec.get("lead_pool_usd") is not None else rec
    camp_segment = str(meta.get("segment") or rec.get("lead_segment") or rec.get("segment") or "b2b").strip().lower()
    camp_language = str(meta.get("language") or rec.get("lead_language") or rec.get("language") or "en").strip().lower()
    camp_profile_raw = str(meta.get("copy_profile") or rec.get("copy_profile") or "default").strip().lower()
    eff_provider = str(
        meta.get("provider")
        or rec.get("provider")
        or ("whatsapp" if is_whatsapp_campaign({"name": campaign_name}) else "telegram")
    ).strip().lower()
    if eff_provider not in ("telegram", "whatsapp"):
        eff_provider = "telegram"

    tmpl = str(step.get("template_text") or "").strip()
    tmpl_low = tmpl.lower()
    csv_step_val = ""
    if step_idx == 0:
        csv_step_val = (rec.get("step1_text") or "").strip()
        has_csv_token = any(
            tok in tmpl_low
            for tok in ("{step1_text}", "{first_touch}", "{первое касание}", "{первое_касание}")
        )
    elif step_idx == 1:
        csv_step_val = (rec.get("step2_text") or "").strip()
        has_csv_token = any(
            tok in tmpl_low
            for tok in ("{step2_text}", "{followup_1}", "{фоллоуап 1}", "{фоллоуап_1}")
        )
    elif step_idx == 2:
        csv_step_val = (rec.get("step3_text") or "").strip()
        has_csv_token = any(
            tok in tmpl_low
            for tok in ("{step3_text}", "{followup_2}", "{фоллоуап 2}", "{фоллоуап_2}")
        )
    else:
        has_csv_token = False

    is_b2b_step0 = step_idx == 0 and _is_b2b_campaign_name(campaign_name) and camp_segment not in ("vacancy", "client_reels", "ru_expert", "gcc_mena")
    sanitize_now = not is_b2b_step0
    is_default_placeholder = (not tmpl) or (tmpl_low in _DEFAULT_BOILERPLATE_TEMPLATES)

    ov_text, _, _ = _extract_custom_step_override(custom, step_idx + 1)
    if ov_text is not None:
        base = render_template(ov_text, rec_ctx, sanitize_brand=True)
    else:
        has_v2_profile = (
            camp_profile_raw not in ("", "default", "b2b_legacy")
            or camp_segment in ("whale", "vacancy", "client_reels", "ru_expert", "ofm", "gcc_mena")
        )
        if not csv_step_val and has_v2_profile and (has_csv_token or is_default_placeholder) and step_idx in (0, 1, 2):
            try:
                from leadgen.outreach_copy import build_outreach_sequence, resolve_copy_profile

                resolved_prof = resolve_copy_profile(
                    camp_profile_raw if camp_profile_raw not in ("", "default") else None,
                    segment=camp_segment,
                    language=camp_language,
                )
                lead_payload = dict(rec_ctx)
                lead_payload.setdefault("segment", camp_segment)
                try:
                    seq = build_outreach_sequence(
                        lead_payload,
                        copy_profile=resolved_prof,
                        segment=camp_segment,
                        language=camp_language,
                        provider=eff_provider,
                        custom_step_templates=custom,
                        showcase_url=str(rec_ctx.get("showcase_url") or ""),
                    )
                except ValueError:
                    # Language mismatch between copy_profile and campaign.language: build with profile's natural language so language lock catches it cleanly
                    seq = build_outreach_sequence(
                        lead_payload,
                        copy_profile=resolved_prof,
                        segment=camp_segment,
                        provider=eff_provider,
                        custom_step_templates=custom,
                        showcase_url=str(rec_ctx.get("showcase_url") or ""),
                    )
                seq_texts = (seq.step1_text, seq.step2_text, seq.step3_text)
                if seq_texts[step_idx]:
                    return _sanitize_legacy_brand(seq_texts[step_idx])
            except Exception as exc:
                logger.debug("outreach_copy sequence fallback for step %s: %s", step_idx + 1, exc)

        if csv_step_val and not has_csv_token and is_default_placeholder:
            base = render_template(csv_step_val, rec_ctx, sanitize_brand=sanitize_now)
        else:
            base = render_template(tmpl, rec_ctx, sanitize_brand=sanitize_now)

    offer_tail = str(step.get("offer_tail") or "").strip()
    if offer_tail:
        tail_rendered = render_template(offer_tail, rec_ctx, sanitize_brand=sanitize_now)
        if tail_rendered and tail_rendered not in base:
            base = f"{base}\n\n{tail_rendered}".strip()

    if eff_provider == "whatsapp" and step_idx == 2:
        try:
            from leadgen.outreach_copy import VLAD_STEP3_TEXT, render_whale_whatsapp_step3

            if base.strip() == VLAD_STEP3_TEXT:
                brand_hint = str(rec_ctx.get("brand") or rec_ctx.get("company") or "").strip()
                return render_whale_whatsapp_step3(brand_hint)
        except ImportError:
            if "doing me dirty" in base.lower():
                brand_hint = str(rec_ctx.get("brand") or rec_ctx.get("company") or "your brand").strip()
                return (
                    "Hey, bumping this once in case it got buried. "
                    f"Happy to send 3 quick demo reels for {brand_hint} whenever you want to take a look."
                )

    if camp_profile_raw in ("softugc_v3", "softugc_v3_ru") and step_idx in (0, 1, 2):
        try:
            from leadgen.outreach_copy import build_outreach_sequence
            from leadgen.softugc_v3_copy import has_v3_legacy_or_tag_violation

            has_v3_bad, _ = has_v3_legacy_or_tag_violation(
                base, step_order=step_idx + 1, lead_name=str(rec_ctx.get("name") or "")
            )
            if has_v3_bad:
                v3_lang = "ru" if camp_profile_raw == "softugc_v3_ru" else "en"
                seq_heal = build_outreach_sequence(
                    dict(rec_ctx),
                    copy_profile=camp_profile_raw,
                    segment=camp_segment,
                    language=v3_lang,
                    provider=eff_provider,
                    custom_step_templates=custom,
                    showcase_url=str(rec_ctx.get("showcase_url") or ""),
                )
                heal_texts = (seq_heal.step1_text, seq_heal.step2_text, seq_heal.step3_text)
                if heal_texts[step_idx]:
                    return _sanitize_legacy_brand(heal_texts[step_idx])
        except Exception as exc:
            logger.warning("softugc_v3 self-heal failed in _render_step_text: %s", exc)

    if is_b2b_step0 and ov_text is None and camp_profile_raw not in ("softugc_v3", "softugc_v3_ru"):
        if _needs_legacy_vlad_step1_upgrade(base):
            from leadgen.outreach_copy import upgrade_to_vlad_step1

            eff_profile = ""
            if camp_profile_raw not in ("", "default"):
                eff_profile = camp_profile_raw
            elif camp_segment == "whale":
                eff_profile = "whale_mass"
            return upgrade_to_vlad_step1(
                base,
                company=str(rec.get("company") or ""),
                name=str(rec.get("name") or ""),
                site=str(rec.get("website") or ""),
                category=str(rec.get("category") or rec.get("lead_niche") or ""),
                their_angle=str(rec.get("their_angle") or rec.get("note") or ""),
                copy_profile=eff_profile,
                segment=camp_segment,
            )
        return _sanitize_legacy_brand(base)
    return base


def _normalize_steps(
    steps: list | None,
    *,
    is_whatsapp: bool = False,
    default_language: str = "ru",
    expected_language: str | None = None,
) -> list[dict]:
    if not steps:
        def_lang = str(default_language or "").strip().lower()
        if def_lang == "en":
            eff_default_tmpl = "Hey {name}! Quick note about SoftUGC."
        elif def_lang == "ar":
            eff_default_tmpl = "مرحباً {name}، تواصل سريع بخصوص SoftUGC."
        else:
            eff_default_tmpl = "Привет, {name}! Пишу по поводу сотрудничества."
        return [
            {
                "step_order": 1,
                "delay_hours": 0,
                "template_text": eff_default_tmpl,
                "image_url": None,
            }
        ]
    explicit_orders = [
        step.get("step_order")
        for step in steps
        if isinstance(step, dict) and step.get("step_order") is not None
    ]
    if explicit_orders:
        parsed_orders: list[int] = []
        for raw_ord in explicit_orders:
            if isinstance(raw_ord, bool):
                raise ValueError("Некорректный step_order")
            try:
                parsed_orders.append(int(raw_ord))
            except (TypeError, ValueError):
                raise ValueError("step_order должен быть целым числом") from None
        if len(explicit_orders) == len(steps) and parsed_orders != list(range(1, len(steps) + 1)):
            raise ValueError(
                "Нарушен порядок шагов: Step 1 должен идти строго до follow-up (1, 2, 3...)"
            )
    normalized = []
    for idx, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise ValueError("Некорректный формат шага цепочки")
        text = str(step.get("template_text") or "").strip()
        image_url = str(step.get("image_url") or "").strip() or None
        if is_whatsapp and idx == 3:
            image_url = None
        if not text and not image_url:
            raise ValueError("Укажите текст сообщения для каждого шага")
        if _has_legacy_creatoros_brand(text):
            raise ValueError("Запрещено использовать устаревший бренд CreatorOS в шаблоне шага")
        if idx == 1 and _is_followup_step1_violation(text):
            raise ValueError("Step 1 не может содержать текст или токен follow-up")
        if expected_language:
            lang_err = _validate_template_text_language(
                text, expected_language, label=f"Step {idx}"
            )
            if lang_err:
                raise ValueError(lang_err)
        delay_raw = step.get("delay_hours", 0 if idx == 1 else 24)
        try:
            delay_hours = max(0, int(delay_raw or 0))
        except (TypeError, ValueError):
            raise ValueError("Задержка шага должна быть числом часов") from None
        normalized.append(
            {
                "step_order": idx,
                "delay_hours": delay_hours,
                "template_text": text,
                "image_url": image_url,
            }
        )
    return normalized


def _normalize_custom_step_templates_json(
    raw: str | dict | None,
    *,
    expected_language: str | None = None,
) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise ValueError(f"Некорректный JSON в custom_step_templates_json: {exc}") from exc
    elif isinstance(raw, Mapping):
        parsed = dict(raw)
    else:
        raise ValueError("custom_step_templates_json должен быть JSON-объектом")
    if not isinstance(parsed, dict):
        raise ValueError("custom_step_templates_json должен быть JSON-объектом")
    serialized = json.dumps(parsed, ensure_ascii=False)
    if _has_legacy_creatoros_brand(serialized):
        raise ValueError("Запрещено использовать устаревший бренд CreatorOS в custom_step_templates_json")
    if expected_language:
        for key_label, tmpl_txt in _iter_custom_template_step_texts(parsed):
            lang_err = _validate_template_text_language(
                tmpl_txt, expected_language, label=f"custom_step_templates.{key_label}"
            )
            if lang_err:
                raise ValueError(lang_err)
    return serialized


def create_campaign(
    conn,
    name: str,
    account_id: int | None = None,
    daily_limit: int = 20,
    steps: list | None = None,
    account_ids: list[int] | None = None,
    status: str | None = None,
    leadgen_enabled: bool | None = None,
    leadgen_daily_quota: int | None = None,
    leadgen_sources: list[str] | None = None,
    segment: str | None = None,
    language: str | None = None,
    copy_profile: str | None = None,
    exclude_from_airtable: bool | int | None = None,
    custom_step_templates_json: str | dict | None = None,
) -> dict:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Укажите название рассылки")
    if isinstance(daily_limit, bool) or not isinstance(daily_limit, int) or not (1 <= int(daily_limit) <= 500):
        raise ValueError("Лимит должен быть от 1 до 500 сообщений в сутки")
    initial_status = (status or "draft").strip()
    if initial_status not in CAMPAIGN_STATUSES:
        raise ValueError("Неизвестный статус рассылки")
    resolved_ids = _parse_account_ids(account_id, account_ids)
    for aid in resolved_ids:
        acc = conn.execute("SELECT id FROM accounts WHERE id = ?", (aid,)).fetchone()
        if acc is None:
            raise ValueError("Аккаунт не найден")
    primary_account_id = resolved_ids[0] if resolved_ids else None
    account_ids_json = json.dumps(resolved_ids)

    eff_segment = str(segment or "").strip().lower() or (
        "ru_expert" if is_ru_expert_campaign(None, name_override=clean_name) else "b2b"
    )
    eff_copy_profile = str(copy_profile or "").strip().lower() or "default"
    if language is not None and str(language).strip():
        eff_language = str(language).strip().lower()
        if eff_language not in ("en", "ru", "ar"):
            raise ValueError(f"Unsupported campaign language: {language!r}")
    else:
        has_cyr_step = bool(
            steps
            and any(
                isinstance(st, Mapping) and _CYRILLIC_CHAR_RE.search(str(st.get("template_text") or ""))
                for st in steps
            )
        )
        has_ar_step = bool(
            steps
            and any(
                isinstance(st, Mapping) and _ARABIC_CHAR_RE.search(str(st.get("template_text") or ""))
                for st in steps
            )
        )
        is_ru_vacancy_name = is_vacancy_campaign_name(clean_name) and not re.search(r"\ben\b", clean_name, re.I)
        if (
            eff_segment == "ru_expert"
            or eff_copy_profile in ("ru_expert", "vacancy_ru")
            or has_cyr_step
            or is_ru_vacancy_name
        ):
            eff_language = "ru"
        elif eff_copy_profile == "gcc_mena_ar" or has_ar_step:
            eff_language = "ar"
        else:
            eff_language = "en"

    eff_exclude_at = (
        1
        if (exclude_from_airtable is True or exclude_from_airtable == 1 or eff_segment == "ru_expert")
        else 0
    )
    eff_custom_templates = _normalize_custom_step_templates_json(
        custom_step_templates_json, expected_language=eff_language
    )

    name_low = clean_name.lower()
    if leadgen_enabled is None:
        lg_enabled_val = 1 if ("leadgen" in name_low and not is_vacancy_campaign_name(clean_name)) else 0
    else:
        lg_enabled_val = 1 if bool(leadgen_enabled) else 0

    if leadgen_daily_quota is None:
        lg_quota_val = int(daily_limit)
    else:
        if isinstance(leadgen_daily_quota, bool) or not isinstance(leadgen_daily_quota, int) or not (0 <= int(leadgen_daily_quota) <= 500):
            raise ValueError("Квота лидгена должна быть от 0 до 500")
        lg_quota_val = int(leadgen_daily_quota)

    if leadgen_sources is None:
        lg_sources_list: list[str] = []
    elif isinstance(leadgen_sources, (list, tuple, set)):
        lg_sources_list = [str(s).strip() for s in leadgen_sources if str(s or "").strip()]
    else:
        raise ValueError("leadgen_sources должен быть списком строк")
    lg_sources_json = json.dumps(lg_sources_list, ensure_ascii=False)

    if initial_status == "running" and resolved_ids:
        cand_violations = find_vacancy_account_pool_violations(
            conn,
            None,
            camp={
                "name": clean_name,
                "account_id": primary_account_id,
                "account_ids": resolved_ids,
                "leadgen_sources_json": lg_sources_json,
                "segment": eff_segment,
                "copy_profile": eff_copy_profile,
            },
        )
        if cand_violations:
            raise ValueError("; ".join(v["message"] for v in cand_violations))

    acc_provs = {_account_provider(conn, aid) for aid in resolved_ids}
    is_wa_camp = (acc_provs == {"whatsapp"}) or is_whatsapp_campaign({"name": clean_name})
    norm_steps = _normalize_steps(
        steps,
        is_whatsapp=is_wa_camp,
        default_language=eff_language,
        expected_language=eff_language,
    )
    now = utc_now()
    camp_cols = _table_columns_set(conn, "campaigns")
    insert_cols = [
        "name",
        "account_id",
        "account_ids_json",
        "daily_limit",
        "status",
        "leadgen_enabled",
        "leadgen_daily_quota",
        "leadgen_sources_json",
        "created_at",
        "updated_at",
    ]
    insert_vals: list[Any] = [
        clean_name,
        primary_account_id,
        account_ids_json,
        int(daily_limit),
        initial_status,
        lg_enabled_val,
        lg_quota_val,
        lg_sources_json,
        now,
        now,
    ]
    for col_name, col_val in (
        ("segment", eff_segment),
        ("language", eff_language),
        ("copy_profile", eff_copy_profile),
        ("exclude_from_airtable", eff_exclude_at),
        ("custom_step_templates_json", eff_custom_templates),
    ):
        if col_name in camp_cols:
            insert_cols.append(col_name)
            insert_vals.append(col_val)

    col_sql = ", ".join(insert_cols)
    ph_sql = ", ".join("?" for _ in insert_cols)
    cur = conn.execute(
        f"INSERT INTO campaigns ({col_sql}) VALUES ({ph_sql})",
        tuple(insert_vals),
    )
    campaign_id = cur.lastrowid
    for step in norm_steps:
        conn.execute(
            """
            INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, image_url, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id,
                step["step_order"],
                step["delay_hours"],
                step["template_text"],
                step.get("image_url"),
                now,
            ),
        )
    conn.commit()
    return get_campaign(conn, campaign_id)


def update_campaign(
    conn,
    campaign_id: int,
    name: str | None = None,
    account_id: int | None = None,
    daily_limit: int | None = None,
    status: str | None = None,
    steps: list | None = None,
    account_ids: list[int] | None = None,
    leadgen_enabled: bool | None = None,
    leadgen_daily_quota: int | None = None,
    leadgen_sources: list[str] | None = None,
    segment: str | None = None,
    language: str | None = None,
    copy_profile: str | None = None,
    exclude_from_airtable: bool | int | None = None,
    custom_step_templates_json: str | dict | None = None,
) -> dict:
    row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if row is None:
        raise LookupError("campaign")
    current = as_dict(row)
    new_name = current["name"] if name is None else (name or "").strip()
    if not new_name:
        raise ValueError("Укажите название рассылки")
    new_limit = current["daily_limit"] if daily_limit is None else daily_limit
    if isinstance(new_limit, bool) or not isinstance(new_limit, int) or not (1 <= int(new_limit) <= 500):
        raise ValueError("Лимит должен быть от 1 до 500 сообщений в сутки")

    if account_ids is not None:
        resolved_ids = _parse_account_ids(account_id, account_ids)
    elif account_id is not None:
        resolved_ids = _parse_account_ids(account_id, None)
    else:
        resolved_ids = _parse_account_ids(current.get("account_id"), current.get("account_ids_json"))

    for aid in resolved_ids:
        acc = conn.execute("SELECT id FROM accounts WHERE id = ?", (aid,)).fetchone()
        if acc is None:
            raise ValueError("Аккаунт не найден")
    primary_account_id = resolved_ids[0] if resolved_ids else None
    account_ids_json = json.dumps(resolved_ids)

    new_status = current["status"] if status is None else status
    if new_status not in CAMPAIGN_STATUSES:
        raise ValueError("Неизвестный статус рассылки")

    if leadgen_enabled is None:
        new_lg_enabled = int(current.get("leadgen_enabled") or 0)
    else:
        new_lg_enabled = 1 if bool(leadgen_enabled) else 0

    if leadgen_daily_quota is None:
        new_lg_quota = int(current.get("leadgen_daily_quota") if current.get("leadgen_daily_quota") is not None else 20)
    else:
        if isinstance(leadgen_daily_quota, bool) or not isinstance(leadgen_daily_quota, int) or not (0 <= int(leadgen_daily_quota) <= 500):
            raise ValueError("Квота лидгена должна быть от 0 до 500")
        new_lg_quota = int(leadgen_daily_quota)

    if leadgen_sources is None:
        new_lg_sources_json = current.get("leadgen_sources_json") or "[]"
    elif isinstance(leadgen_sources, (list, tuple, set)):
        clean_src = [str(s).strip() for s in leadgen_sources if str(s or "").strip()]
        new_lg_sources_json = json.dumps(clean_src, ensure_ascii=False)
    else:
        raise ValueError("leadgen_sources должен быть списком строк")

    new_segment = (
        str(current.get("segment") or "b2b")
        if segment is None
        else (str(segment).strip().lower() or "b2b")
    )
    if language is None:
        new_language = str(current.get("language") or "en").strip().lower() or "en"
    else:
        new_language = str(language).strip().lower()
        if new_language not in ("en", "ru", "ar"):
            raise ValueError(f"Unsupported campaign language: {language!r}")
    new_copy_profile = (
        str(current.get("copy_profile") or "default")
        if copy_profile is None
        else (str(copy_profile).strip().lower() or "default")
    )
    if exclude_from_airtable is None:
        new_exclude_at = int(current.get("exclude_from_airtable") or 0)
    else:
        new_exclude_at = 1 if bool(exclude_from_airtable) else 0
    if custom_step_templates_json is None:
        new_custom_templates = current.get("custom_step_templates_json")
        if language is not None and new_custom_templates:
            _normalize_custom_step_templates_json(
                new_custom_templates, expected_language=new_language
            )
    else:
        new_custom_templates = _normalize_custom_step_templates_json(
            custom_step_templates_json, expected_language=new_language
        )

    if new_status == "running" and resolved_ids:
        cand_violations = find_vacancy_account_pool_violations(
            conn,
            int(campaign_id),
            camp={
                "name": new_name,
                "account_id": primary_account_id,
                "account_ids": resolved_ids,
                "leadgen_sources_json": new_lg_sources_json,
                "segment": new_segment,
                "copy_profile": new_copy_profile,
            },
        )
        if cand_violations:
            raise ValueError("; ".join(v["message"] for v in cand_violations))

    now = utc_now()
    camp_cols = _table_columns_set(conn, "campaigns")
    set_clauses = [
        "name = ?",
        "account_id = ?",
        "account_ids_json = ?",
        "daily_limit = ?",
        "status = ?",
        "leadgen_enabled = ?",
        "leadgen_daily_quota = ?",
        "leadgen_sources_json = ?",
        "updated_at = ?",
    ]
    set_vals: list[Any] = [
        new_name,
        primary_account_id,
        account_ids_json,
        int(new_limit),
        new_status,
        new_lg_enabled,
        new_lg_quota,
        new_lg_sources_json,
        now,
    ]
    for col_name, col_val in (
        ("segment", new_segment),
        ("language", new_language),
        ("copy_profile", new_copy_profile),
        ("exclude_from_airtable", new_exclude_at),
        ("custom_step_templates_json", new_custom_templates),
    ):
        if col_name in camp_cols:
            set_clauses.append(f"{col_name} = ?")
            set_vals.append(col_val)
    set_vals.append(campaign_id)
    if steps is not None:
        acc_provs = {_account_provider(conn, aid) for aid in resolved_ids}
        is_wa_camp = (acc_provs == {"whatsapp"}) or is_whatsapp_campaign({"name": new_name})
        norm_steps = _normalize_steps(
            steps,
            is_whatsapp=is_wa_camp,
            default_language=new_language,
            expected_language=new_language,
        )
    elif language is not None:
        existing_steps = conn.execute(
            "SELECT step_order, template_text FROM campaign_steps WHERE campaign_id = ? ORDER BY step_order",
            (campaign_id,),
        ).fetchall()
        for es in existing_steps:
            lang_err = _validate_template_text_language(
                es["template_text"], new_language, label=f"Step {int(es['step_order'])}"
            )
            if lang_err:
                raise ValueError(lang_err)
    conn.execute(
        f"UPDATE campaigns SET {', '.join(set_clauses)} WHERE id = ?",
        tuple(set_vals),
    )
    if steps is not None:
        conn.execute("DELETE FROM campaign_steps WHERE campaign_id = ?", (campaign_id,))
        for step in norm_steps:
            conn.execute(
                """
                INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, image_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    step["step_order"],
                    step["delay_hours"],
                    step["template_text"],
                    step.get("image_url"),
                    now,
                ),
            )
    conn.commit()
    return get_campaign(conn, campaign_id)


def delete_campaign(conn, campaign_id: int) -> dict:
    row = conn.execute(
        "SELECT id, name, status FROM campaigns WHERE id = ?",
        (int(campaign_id),),
    ).fetchone()
    if row is None:
        raise LookupError("campaign")
    if str(row["status"] or "") == "running":
        raise ValueError("Сначала поставьте рассылку на паузу перед удалением")
    cid = int(campaign_id)
    conn.execute("DELETE FROM campaign_steps WHERE campaign_id = ?", (cid,))
    conn.execute("DELETE FROM campaign_recipients WHERE campaign_id = ?", (cid,))
    conn.execute("DELETE FROM campaigns WHERE id = ?", (cid,))
    conn.commit()
    return {"deleted": True, "id": cid, "name": row["name"]}


def _parse_hhmm(raw: str | None, default_minutes: int = 540) -> int:
    s = str(raw or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if not m:
        return default_minutes
    hh = min(23, max(0, int(m.group(1))))
    mm = min(59, max(0, int(m.group(2))))
    return hh * 60 + mm


def _get_kv(conn, key: str, default: str | None = None) -> str | None:
    try:
        row = conn.execute("SELECT value FROM kv_settings WHERE key = ?", (key,)).fetchone()
        if row is not None:
            return str(row["value"])
    except Exception:
        pass
    return default


def _set_kv(conn, key: str, value: str) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO kv_settings (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, str(value), now),
    )


def is_autopilot_enabled(conn) -> bool:
    val = _get_kv(conn, "outreach_autopilot_enabled", "1")
    return str(val).strip().lower() not in ("0", "false", "off", "no")


def evaluate_schedule_window(
    schedule: dict,
    now_dt: datetime | None = None,
    autopilot_enabled: bool = True,
    now: datetime | None = None,
) -> dict:
    effective_now = now_dt if now_dt is not None else now
    tz_name = str(schedule.get("timezone") or "UTC").strip() or "UTC"
    try:
        tz_obj = ZoneInfo(tz_name)
    except Exception:
        tz_obj = timezone.utc

    if effective_now is None:
        now_utc = datetime.now(timezone.utc)
    elif effective_now.tzinfo is None:
        now_utc = effective_now.replace(tzinfo=timezone.utc)
    else:
        now_utc = effective_now.astimezone(timezone.utc)

    local_dt = now_utc.astimezone(tz_obj)
    day_key = WEEKDAY_KEYS[local_dt.weekday()]
    days = schedule.get("days") if isinstance(schedule.get("days"), dict) else DEFAULT_SCHEDULE_DAYS
    today_cfg = days.get(day_key) if isinstance(days.get(day_key), dict) else DEFAULT_SCHEDULE_DAYS[day_key]

    enabled_today = bool(today_cfg.get("enabled", False))
    start_str = str(today_cfg.get("start") or "09:00").strip()
    end_str = str(today_cfg.get("end") or "18:00").strip()
    start_min = _parse_hhmm(start_str, 9 * 60)
    end_min = _parse_hhmm(end_str, 18 * 60)
    cur_min = local_dt.hour * 60 + local_dt.minute

    within_window = False
    if not enabled_today:
        reason = "day_disabled"
    else:
        if start_min < end_min:
            within_window = start_min <= cur_min < end_min
        else:
            within_window = cur_min >= start_min or cur_min <= end_min
        reason = "within_window" if within_window else "outside_hours"

    next_run_at: str | None = None
    if not autopilot_enabled:
        next_run_label = "Автопилот выключен"
    elif within_window:
        next_dt = now_utc + timedelta(seconds=30)
        next_run_at = next_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        next_run_label = (
            f"Активен · окно {WEEKDAY_RU.get(day_key, day_key)} {start_str}–{end_str} {tz_name} · след. проверка через 30 сек"
        )
    else:
        found_label = None
        for offset in range(0, 8):
            cand_local = local_dt + timedelta(days=offset)
            cand_key = WEEKDAY_KEYS[cand_local.weekday()]
            cand_cfg = days.get(cand_key) if isinstance(days.get(cand_key), dict) else DEFAULT_SCHEDULE_DAYS[cand_key]
            if not bool(cand_cfg.get("enabled", False)):
                continue
            cand_start = str(cand_cfg.get("start") or "09:00").strip()
            cand_start_min = _parse_hhmm(cand_start, 9 * 60)
            if offset == 0 and cur_min >= cand_start_min:
                continue
            sh, sm = divmod(cand_start_min, 60)
            target_local = cand_local.replace(hour=sh, minute=sm, second=0, microsecond=0)
            next_run_at = target_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            found_label = f"Ожидание окна · след. запуск: {WEEKDAY_RU.get(cand_key, cand_key)} {cand_start} ({tz_name})"
            break
        next_run_label = found_label or "Нет активных дней в расписании"

    return {
        "within_window": within_window,
        "reason": reason,
        "current_day": day_key,
        "local_time": local_dt.strftime("%H:%M"),
        "timezone": tz_name,
        "window_start": start_str,
        "window_end": end_str,
        "next_run_at": next_run_at,
        "next_run_label": next_run_label,
    }


def is_within_outreach_schedule(
    schedule_or_conn,
    now_dt: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    effective_now = now_dt if now_dt is not None else now
    if isinstance(schedule_or_conn, sqlite3.Connection) or (
        schedule_or_conn is not None and hasattr(schedule_or_conn, "execute")
    ):
        sched = get_outreach_schedule(schedule_or_conn, now_dt=effective_now)
    else:
        sched = schedule_or_conn
    return bool(evaluate_schedule_window(sched, now_dt=effective_now)["within_window"])


def get_outreach_schedule(conn, now_dt: datetime | None = None) -> dict:
    row = conn.execute("SELECT * FROM outreach_schedule WHERE id = 1").fetchone()
    if row is None:
        now = utc_now()
        days_copy = {k: dict(v) for k, v in DEFAULT_SCHEDULE_DAYS.items()}
        conn.execute(
            """
            INSERT INTO outreach_schedule (id, timezone, days_json, updated_at)
            VALUES (1, 'UTC', ?, ?)
            """,
            (json.dumps(days_copy), now),
        )
        conn.commit()
        tz_val = "UTC"
        days_out = days_copy
        updated_at = now
    else:
        d = as_dict(row)
        try:
            parsed_days = json.loads(d.get("days_json") or "{}")
        except Exception:
            parsed_days = {}
        days_out = {}
        for day_key, default_cfg in DEFAULT_SCHEDULE_DAYS.items():
            raw_day = parsed_days.get(day_key) if isinstance(parsed_days, dict) else None
            if isinstance(raw_day, dict):
                days_out[day_key] = {
                    "enabled": bool(raw_day.get("enabled", default_cfg["enabled"])),
                    "start": str(raw_day.get("start") or default_cfg["start"]).strip(),
                    "end": str(raw_day.get("end") or default_cfg["end"]).strip(),
                }
            else:
                days_out[day_key] = dict(default_cfg)
        tz_val = d.get("timezone") or "UTC"
        updated_at = d.get("updated_at") or utc_now()

    enabled = is_autopilot_enabled(conn)
    base_sched = {"timezone": tz_val, "days": days_out}
    win = evaluate_schedule_window(base_sched, now_dt=now_dt, autopilot_enabled=enabled)
    last_tick = _get_kv(conn, "outreach_autopilot_last_tick", None)
    return {
        "timezone": tz_val,
        "days": days_out,
        "updated_at": updated_at,
        "autopilot_enabled": enabled,
        "within_window": win["within_window"],
        "next_run_at": win["next_run_at"],
        "next_run_label": win["next_run_label"],
        "last_tick_at": last_tick,
    }


def update_outreach_schedule(
    conn,
    timezone: str = "UTC",
    days: dict | None = None,
    autopilot_enabled: bool | None = None,
    timezone_name: str | None = None,
) -> dict:
    clean_tz = (timezone_name or timezone or "UTC").strip() or "UTC"
    if not isinstance(days, dict):
        raise ValueError("Некорректный формат дней расписания")
    current = get_outreach_schedule(conn)["days"]
    merged = {}
    for day_key, default_cfg in DEFAULT_SCHEDULE_DAYS.items():
        base_cfg = current.get(day_key, default_cfg)
        incoming = days.get(day_key)
        if isinstance(incoming, dict):
            merged[day_key] = {
                "enabled": bool(incoming.get("enabled", base_cfg["enabled"])),
                "start": str(incoming.get("start") or base_cfg["start"]).strip(),
                "end": str(incoming.get("end") or base_cfg["end"]).strip(),
            }
        else:
            merged[day_key] = dict(base_cfg)
    now = utc_now()
    conn.execute(
        """
        INSERT INTO outreach_schedule (id, timezone, days_json, updated_at)
        VALUES (1, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            timezone = excluded.timezone,
            days_json = excluded.days_json,
            updated_at = excluded.updated_at
        """,
        (clean_tz, json.dumps(merged), now),
    )
    if autopilot_enabled is not None:
        _set_kv(conn, "outreach_autopilot_enabled", "1" if autopilot_enabled else "0")
    conn.commit()
    return get_outreach_schedule(conn)


def get_autopilot_status(conn, now_dt: datetime | None = None) -> dict:
    sched = get_outreach_schedule(conn, now_dt=now_dt)
    running_rows = conn.execute(
        "SELECT id, name, daily_limit FROM campaigns WHERE status = 'running' ORDER BY id"
    ).fetchall()
    return {
        "enabled": sched["autopilot_enabled"],
        "autopilot_enabled": sched["autopilot_enabled"],
        "within_window": sched["within_window"],
        "timezone": sched["timezone"],
        "next_run_at": sched["next_run_at"],
        "next_run_label": sched["next_run_label"],
        "last_tick_at": sched["last_tick_at"],
        "running_campaigns_count": len(running_rows),
        "running_campaign_ids": [int(r["id"]) for r in running_rows],
        "schedule": sched,
    }


def set_autopilot_enabled(
    conn,
    enabled: bool,
    activate_drafts: bool = False,
    now_dt: datetime | None = None,
) -> dict:
    _set_kv(conn, "outreach_autopilot_enabled", "1" if enabled else "0")
    if enabled and activate_drafts:
        now = utc_now()
        cand_camps = conn.execute(
            """
            SELECT id, name, leadgen_sources_json FROM campaigns
            WHERE status IN ('draft', 'paused')
              AND EXISTS (
                  SELECT 1 FROM campaign_recipients r
                  WHERE r.campaign_id = campaigns.id
                    AND r.status IN ('pending', 'in_progress')
              )
            """
        ).fetchall()
        wake_ids = [
            int(r["id"])
            for r in cand_camps
            if not is_vacancy_campaign(as_dict(r))
        ]
        if wake_ids:
            ph_wake = ",".join("?" for _ in wake_ids)
            conn.execute(
                f"UPDATE campaigns SET status = 'running', updated_at = ? WHERE id IN ({ph_wake})",
                (now, *wake_ids),
            )
    conn.commit()
    return get_autopilot_status(conn, now_dt=now_dt)



def _detect_delimiter(sample: str) -> str:
    first_line = ""
    for line in sample.splitlines():
        if line.strip():
            first_line = line
            break
    if "\t" in first_line:
        return "\t"
    if ";" in first_line and first_line.count(";") >= first_line.count(","):
        return ";"
    return ","


def _build_col_map(
    headers: list[str], column_mapping: dict | None = None
) -> dict[int, str]:
    header_lower = [c.lower().strip().lstrip("\ufeff") for c in headers]
    col_map: dict[int, str] = {}
    for idx, col in enumerate(header_lower):
        alias = HEADER_ALIASES.get(col)
        if alias:
            col_map[idx] = alias

    if isinstance(column_mapping, dict) and column_mapping:
        header_by_lower = {c.lower().strip().lstrip("\ufeff"): idx for idx, c in enumerate(headers)}
        for k, v in column_mapping.items():
            k_str = str(k or "").strip()
            v_str = str(v or "").strip()
            if not k_str or not v_str:
                continue
            if k_str in TARGET_CSV_FIELDS:
                target_field = k_str
                col_ref = v_str
            elif v_str in TARGET_CSV_FIELDS:
                target_field = v_str
                col_ref = k_str
            else:
                continue

            matched_idx = header_by_lower.get(col_ref.lower().lstrip("\ufeff"))
            if matched_idx is None and col_ref.isdigit():
                idx_candidate = int(col_ref)
                if 0 <= idx_candidate < len(headers):
                    matched_idx = idx_candidate
            if matched_idx is not None:
                for old_idx, old_field in list(col_map.items()):
                    if old_field == target_field:
                        col_map.pop(old_idx, None)
                col_map[matched_idx] = target_field
    return col_map


def _looks_like_data_cell(val: str) -> bool:
    v = (val or "").strip()
    if not v:
        return False
    if v.startswith("@") or "t.me/" in v.lower():
        return True
    if re.fullmatch(r"\+?\d[\d\s\-()]{6,18}", v):
        return True
    return False


def preview_campaign_csv(csv_text: str) -> dict:
    raw = (csv_text or "").strip()
    if not raw:
        raise ValueError("Вставьте строки CSV или выберите файл с контактами")
    delimiter = _detect_delimiter(raw)
    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    rows = [[cell.strip() for cell in row] for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        raise ValueError("В таблице CSV нет строк с контактами")

    first_clean = [c.strip().lstrip("\ufeff") for c in rows[0]]
    first_lower = [c.lower() for c in first_clean]
    is_header = any(col in HEADER_ALIASES for col in first_lower) or (
        len(rows) >= 2 and not any(_looks_like_data_cell(c) for c in first_clean)
    )

    if is_header:
        headers = first_clean
        data_rows = rows[1:]
        col_map = _build_col_map(headers)
    else:
        max_cols = max(len(r) for r in rows)
        headers = [f"Колонка {i + 1}" for i in range(max_cols)]
        data_rows = rows
        default_fields = ["name", "username", "phone", "company", "note"]
        col_map = {i: default_fields[i] for i in range(min(len(headers), len(default_fields)))}

    detected_mapping: dict[str, str] = {}
    for idx, field in col_map.items():
        if idx < len(headers) and field not in detected_mapping:
            detected_mapping[field] = headers[idx]

    sample_rows = []
    for r in data_rows[:5]:
        row_dict = {}
        for idx, h in enumerate(headers):
            row_dict[h] = r[idx] if idx < len(r) else ""
        sample_rows.append(row_dict)

    return {
        "headers": headers,
        "sample_rows": sample_rows,
        "detected_mapping": detected_mapping,
        "total_rows": len(data_rows),
    }


def _parse_csv_rows(csv_text: str, column_mapping: dict | None = None) -> list[dict]:
    raw = (csv_text or "").strip()
    if not raw:
        raise ValueError("Вставьте строки CSV или выберите файл с контактами")
    delimiter = _detect_delimiter(raw)
    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    rows = [[cell.strip() for cell in row] for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        raise ValueError("В таблице CSV нет строк с контактами")

    first_clean = [c.strip().lstrip("\ufeff") for c in rows[0]]
    first_lower = [c.lower() for c in first_clean]
    has_explicit_mapping = bool(isinstance(column_mapping, dict) and column_mapping)
    is_header = (
        any(col in HEADER_ALIASES for col in first_lower)
        or has_explicit_mapping
        or (len(rows) >= 2 and not any(_looks_like_data_cell(c) for c in first_clean))
    )

    parsed = []
    if is_header:
        headers = first_clean
        col_map = _build_col_map(rows[0], column_mapping=column_mapping)
        data_rows = rows[1:]
        for r in data_rows:
            item: dict = {}
            extra_fields: dict[str, str] = {}
            for idx, h_name in enumerate(headers):
                val = r[idx] if idx < len(r) else ""
                if h_name:
                    extra_fields[h_name] = val
                field = col_map.get(idx)
                if field and val:
                    item[field] = val
            if not any(item.get(k) for k in ("username", "name", "phone", "company")):
                # Fallback auto-detection when CSV uses custom column names
                for idx, val in enumerate(r):
                    v = (val or "").strip()
                    if not v:
                        continue
                    if (v.startswith("@") or "t.me/" in v.lower()) and not item.get("username"):
                        item["username"] = v
                    elif re.fullmatch(r"\+?\d[\d\s\-()]{6,18}", v) and not item.get("phone"):
                        item["phone"] = v
                    elif not item.get("name") and idx <= 2:
                        item["name"] = v
            if item or any(extra_fields.values()):
                item["extra_fields"] = extra_fields
                item["_headers"] = headers
                parsed.append(item)
    else:
        for r in rows:
            c0 = r[0] if len(r) > 0 else ""
            c1 = r[1] if len(r) > 1 else ""
            c2 = r[2] if len(r) > 2 else ""
            c3 = r[3] if len(r) > 3 else ""
            c4 = r[4] if len(r) > 4 else ""
            if c0.startswith("@") or "t.me/" in c0.lower() or (
                re.fullmatch(r"[A-Za-z0-9_]{3,32}", c0) and (" " in c1 or re.search(r"[А-Яа-яЁё]", c1))
            ):
                username, name = c0, c1
            else:
                name, username = c0, c1
            parsed.append(
                {
                    "name": name,
                    "username": username,
                    "phone": c2,
                    "company": c3,
                    "note": c4,
                }
            )
    return parsed


def _account_provider(conn, account_id: int | None) -> str:
    if account_id is None:
        return "telegram"
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(account_id),)).fetchone()
    if row is None:
        return "telegram"
    prov = (as_dict(row).get("provider") or "telegram").strip().lower()
    return prov if prov in ("telegram", "whatsapp") else "telegram"


def _resolve_or_create_lead(conn, account_id: int | None, item: dict, now: str) -> tuple[int, int]:
    provider = str(item.get("provider") or _account_provider(conn, account_id) or "telegram").strip().lower()
    if provider not in ("telegram", "whatsapp"):
        provider = "telegram"
    username = _clean_handle(item.get("username"))
    company = _clean_company_title(item.get("company"))
    name = (item.get("name") or "").strip() or None
    phone = (item.get("phone") or "").strip() or None
    note = (item.get("note") or "").strip() or None
    their_angle = (item.get("their_angle") or "").strip() or None
    website_raw = (item.get("website") or "").strip()
    url_val = None
    if website_raw:
        if re.match(r"^https?://", website_raw, flags=re.IGNORECASE):
            url_val = website_raw
        else:
            url_val = f"https://{website_raw}"

    tg_id_raw = item.get("telegram_user_id")
    tg_id = None
    if tg_id_raw is not None and str(tg_id_raw).strip():
        try:
            tg_id = int(str(tg_id_raw).strip())
        except ValueError:
            tg_id = None
    if tg_id is None and provider == "whatsapp" and phone:
        digits = re.sub(r"\D", "", phone)
        if len(digits) >= 7:
            tg_id = int(digits[-15:])

    lead_row = None
    if tg_id is not None:
        lead_row = conn.execute(
            "SELECT * FROM leads WHERE telegram_user_id = ? ORDER BY id LIMIT 1",
            (tg_id,),
        ).fetchone()
    if lead_row is None and username:
        lead_row = conn.execute(
            "SELECT * FROM leads WHERE lower(username) = lower(?) ORDER BY id LIMIT 1",
            (username,),
        ).fetchone()
    if lead_row is None and phone:
        lead_row = conn.execute(
            "SELECT * FROM leads WHERE phone = ? ORDER BY id LIMIT 1",
            (phone,),
        ).fetchone()

    combined_note = note or their_angle or (f"Компания: {company}" if company else None)
    display_name = name or company or (f"{username} · {company}" if username and company else username) or phone

    if lead_row is not None:
        lead_id = int(lead_row["id"])
        existing_tg_id = lead_row["telegram_user_id"]
        if existing_tg_id is None:
            existing_tg_id = tg_id if tg_id is not None else (900000 + lead_id)
            try:
                conn.execute(
                    "UPDATE leads SET telegram_user_id = ?, updated_at = ? WHERE id = ?",
                    (existing_tg_id, now, lead_id),
                )
            except sqlite3.IntegrityError:
                pass
        if company:
            conn.execute(
                "UPDATE leads SET company = COALESCE(company, ?), description = COALESCE(description, ?), updated_at = ? WHERE id = ?",
                (company, company, now, lead_id),
            )
        if phone and not lead_row["phone"]:
            conn.execute("UPDATE leads SET phone = ?, updated_at = ? WHERE id = ?", (phone, now, lead_id))
        if url_val and not lead_row["url"]:
            conn.execute("UPDATE leads SET url = ?, updated_at = ? WHERE id = ?", (url_val, now, lead_id))
        if combined_note and not lead_row["note"]:
            conn.execute("UPDATE leads SET note = ?, updated_at = ? WHERE id = ?", (combined_note, now, lead_id))
        return lead_id, int(existing_tg_id)

    if tg_id is None:
        import zlib

        seed_str = str(username or phone or display_name or now).lower()
        tg_id = 900000 + (zlib.crc32(seed_str.encode("utf-8")) % 89999) + 10000
    return None, int(tg_id)


def import_campaign_csv(
    conn,
    campaign_id: int,
    csv_text: str,
    column_mapping: dict | None = None,
) -> dict:
    camp_row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if camp_row is None:
        raise LookupError("campaign")
    camp = as_dict(camp_row)
    account_ids = _parse_account_ids(camp.get("account_id"), camp.get("account_ids_json"))
    account_id = account_ids[0] if account_ids else camp.get("account_id")

    contacts = _parse_csv_rows(csv_text, column_mapping=column_mapping)
    existing_rows = conn.execute(
        "SELECT username, phone, lead_id, telegram_user_id FROM campaign_recipients WHERE campaign_id = ?",
        (campaign_id,),
    ).fetchall()
    seen_usernames = {
        str(r["username"]).lower() for r in existing_rows if r["username"]
    }
    seen_phones = {str(r["phone"]) for r in existing_rows if r["phone"]}
    seen_leads = {int(r["lead_id"]) for r in existing_rows if r["lead_id"]}

    now = utc_now()
    imported = 0
    has_step2 = any((r.get("step2_text") or "").strip() for r in contacts)
    has_step3 = any((r.get("step3_text") or "").strip() for r in contacts)
    detected_headers: list[str] = []
    for item in contacts:
        if not detected_headers and item.get("_headers"):
            detected_headers = [str(h) for h in item["_headers"] if str(h).strip()]
        username = _clean_handle(item.get("username"))
        company = _clean_company_title(item.get("company"))
        explicit_name = (item.get("name") or "").strip() or None
        name = explicit_name or company or username
        phone = (item.get("phone") or "").strip() or None
        website = (item.get("website") or "").strip() or None
        category = (item.get("category") or "").strip() or None
        their_angle = (item.get("their_angle") or "").strip() or None
        our_angle = (item.get("our_angle") or "").strip() or None
        hook = (item.get("hook") or "").strip() or None
        note = (item.get("note") or "").strip() or their_angle
        camp_prof = str(camp.get("copy_profile") or "").strip().lower()
        is_v3_camp = camp_prof in ("softugc_v3", "softugc_v3_ru")
        step1_text, error_reason = _clean_step1_text(
            item.get("step1_text"),
            company,
            is_b2b=(_is_b2b_campaign_name(camp.get("name")) and not is_v3_camp),
        )
        step2_text = _sanitize_legacy_brand(item.get("step2_text")).strip() or None
        step3_text = _sanitize_legacy_brand(item.get("step3_text")).strip() or None
        if is_v3_camp and not error_reason and not _is_qa_campaign_name(camp.get("name")):
            from leadgen.outreach_copy import build_outreach_sequence
            from leadgen.softugc_v3_copy import (
                _is_ru_intl_lead,
                has_v3_legacy_or_tag_violation,
                validate_v3_step1,
            )

            v3_lang = "ru" if camp_prof == "softugc_v3_ru" else "en"
            v3_lead_ctx = {
                "name": name,
                "company": company,
                "website": website,
                "category": category,
                "their_angle": their_angle,
                "note": note,
            }
            v3_seq = build_outreach_sequence(
                v3_lead_ctx,
                copy_profile=camp_prof,
                segment=str(camp.get("segment") or "b2b"),
                language=v3_lang,
            )
            if step1_text and not validate_v3_step1(
                step1_text,
                lang=v3_lang,
                allow_tier1=(v3_lang == "en" or _is_ru_intl_lead(v3_lead_ctx)),
            )[0]:
                step1_text = v3_seq.step1_text
            if step2_text and has_v3_legacy_or_tag_violation(
                step2_text, step_order=2, lead_name=str(name or "")
            )[0]:
                step2_text = v3_seq.step2_text
            if step3_text and has_v3_legacy_or_tag_violation(
                step3_text, step_order=3, lead_name=str(name or "")
            )[0]:
                step3_text = v3_seq.step3_text
        camp_lang = str(camp.get("language") or "").strip().lower()
        if not error_reason and camp_lang in ("ru", "en", "ar"):
            for lbl, txt_val in (("step1_text", step1_text), ("step2_text", step2_text), ("step3_text", step3_text)):
                if txt_val:
                    ok_lang, lang_reason = _validate_recipient_copy_language(
                        txt_val, camp_lang, {"name": name}
                    )
                    if not ok_lang:
                        error_reason = f"Заблокировано: несоответствие языка кампании ({camp_lang}, {lbl}): {lang_reason}"
                        break
        if step2_text:
            has_step2 = True
        if step3_text:
            has_step3 = True

        if not any((username, name, phone, item.get("telegram_user_id"))):
            continue
        if username and username.lower() in seen_usernames:
            continue
        if phone and phone in seen_phones:
            continue

        lead_item = dict(item)
        lead_item["company"] = company
        lead_item["name"] = name
        lead_id, tg_id = _resolve_or_create_lead(conn, account_id, lead_item, now)
        if lead_id is not None and lead_id in seen_leads:
            continue

        raw_extra = item.get("extra_fields")
        extra_fields = dict(raw_extra) if isinstance(raw_extra, dict) else {}
        mapped_audience = (item.get("audience") or "").strip()
        if mapped_audience:
            extra_fields["audience"] = mapped_audience
        extra_json = (
            json.dumps(extra_fields, ensure_ascii=False)
            if extra_fields
            else None
        )
        rec_status = "failed" if error_reason else "pending"
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, telegram_user_id, username, name,
                phone, company, note, website, category, their_angle,
                our_angle, hook, step1_text, step2_text, step3_text,
                extra_json, current_step, status, last_sent_at, error_text, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?)
            """,
            (
                campaign_id,
                lead_id,
                tg_id,
                username,
                name or username or phone,
                phone,
                company,
                note,
                website,
                category,
                their_angle,
                our_angle,
                hook,
                step1_text,
                step2_text,
                step3_text,
                extra_json,
                rec_status,
                error_reason,
                now,
                now,
            ),
        )
        if username:
            seen_usernames.add(username.lower())
        if phone:
            seen_phones.add(phone)
        if lead_id is not None:
            seen_leads.add(lead_id)
        imported += 1

    if has_step2 or has_step3:
        existing_steps = conn.execute(
            "SELECT step_order FROM campaign_steps WHERE campaign_id = ? ORDER BY step_order",
            (campaign_id,),
        ).fetchall()
        existing_orders = {int(s["step_order"]) for s in existing_steps}
        if existing_orders:
            if 2 not in existing_orders:
                conn.execute(
                    """
                    INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at)
                    VALUES (?, 2, 24, '{followup_1}', ?)
                    """,
                    (campaign_id, now),
                )
            if has_step3 and 3 not in existing_orders:
                conn.execute(
                    """
                    INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at)
                    VALUES (?, 3, 72, '{followup_2}', ?)
                    """,
                    (campaign_id, now),
                )

    if detected_headers:
        conn.execute(
            "UPDATE campaigns SET csv_headers_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(detected_headers, ensure_ascii=False), now, campaign_id),
        )
    else:
        conn.execute("UPDATE campaigns SET updated_at = ? WHERE id = ?", (now, campaign_id))
    if not is_vacancy_campaign(as_dict(camp_row)):
        conn.execute(
            """
            UPDATE campaigns
            SET status = 'running', updated_at = ?
            WHERE id = ?
              AND status = 'completed'
              AND EXISTS (
                  SELECT 1 FROM campaign_recipients cr
                  WHERE cr.campaign_id = campaigns.id
                    AND cr.status IN ('pending', 'in_progress')
              )
            """,
            (now, campaign_id),
        )
    conn.commit()
    updated_campaign = get_campaign(conn, campaign_id)
    return {
        "imported": imported,
        "total_recipients": updated_campaign["total_recipients"],
        "campaign": updated_campaign,
    }


def enroll_leads_from_crm(
    conn,
    campaign_id: int,
    lead_ids: list[int] | None = None,
    status: str | None = None,
    folder_id: int | None = None,
) -> dict:
    camp_row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if camp_row is None:
        raise LookupError("campaign")
    camp = as_dict(camp_row)
    account_ids = _parse_account_ids(camp.get("account_id"), camp.get("account_ids_json"))
    camp_providers = {_account_provider(conn, aid) for aid in account_ids if aid}
    primary_provider = next(iter(camp_providers)) if len(camp_providers) == 1 else None

    sql = "SELECT * FROM leads"
    clauses = []
    params: list = []
    if lead_ids is not None and len(lead_ids) > 0:
        clean_ids = [int(x) for x in lead_ids if x is not None and not isinstance(x, bool)]
        if not clean_ids:
            raise ValueError("Выберите хотя бы одного лида")
        ph = ",".join("?" for _ in clean_ids)
        clauses.append(f"id IN ({ph})")
        params.extend(clean_ids)
    else:
        if status and str(status).strip():
            clauses.append("status = ?")
            params.append(str(status).strip())
        if folder_id is not None:
            clauses.append("folder_id = ?")
            params.append(int(folder_id))
        if primary_provider is not None:
            clauses.append("COALESCE(provider, 'telegram') = ?")
            params.append(primary_provider)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"

    lead_rows = [as_dict(r) for r in conn.execute(sql, params).fetchall()]

    existing_rows = conn.execute(
        "SELECT username, phone, lead_id, telegram_user_id FROM campaign_recipients WHERE campaign_id = ?",
        (campaign_id,),
    ).fetchall()
    seen_usernames = {str(r["username"]).lower() for r in existing_rows if r["username"]}
    seen_phones = {str(r["phone"]) for r in existing_rows if r["phone"]}
    seen_leads = {int(r["lead_id"]) for r in existing_rows if r["lead_id"]}
    seen_tg_ids = {int(r["telegram_user_id"]) for r in existing_rows if r["telegram_user_id"]}

    now = utc_now()
    imported_count = 0
    skipped_count = 0

    for lead in lead_rows:
        lid = int(lead["id"])
        lead_provider = (lead.get("provider") or primary_provider or "telegram").strip().lower()
        username = _clean_handle(lead.get("username"))
        phone = (lead.get("phone") or "").strip() or None
        tg_id = lead.get("telegram_user_id")
        name = (lead.get("name") or "").strip() or None

        if not username or not tg_id or not phone:
            dlg = conn.execute(
                "SELECT * FROM dialogs WHERE lead_id = ? ORDER BY id LIMIT 1",
                (lid,),
            ).fetchone()
            if dlg is not None:
                dlg_dict = as_dict(dlg)
                if not username and dlg_dict.get("username"):
                    username = _clean_handle(dlg_dict["username"])
                if not tg_id and dlg_dict.get("peer_id"):
                    tg_id = int(dlg_dict["peer_id"])
                if not phone and dlg_dict.get("phone"):
                    phone = str(dlg_dict["phone"]).strip()
                if not name and dlg_dict.get("title"):
                    name = str(dlg_dict["title"]).strip()

        if tg_id is None and lead_provider == "whatsapp" and phone:
            digits = re.sub(r"\D", "", phone)
            if len(digits) >= 7:
                tg_id = int(digits[-15:])

        if tg_id is None:
            tg_id = 900000 + lid
            try:
                conn.execute(
                    "UPDATE leads SET telegram_user_id = ?, updated_at = ? WHERE id = ?",
                    (tg_id, now, lid),
                )
            except sqlite3.IntegrityError:
                pass

        if (
            lid in seen_leads
            or (tg_id and int(tg_id) in seen_tg_ids)
            or (username and username.lower() in seen_usernames)
            or (phone and phone in seen_phones)
        ):
            skipped_count += 1
            continue

        company = (lead.get("company") or lead.get("description") or "").strip() or None
        if name and "·" in name and not company:
            parts = [p.strip() for p in name.split("·", 1)]
            if len(parts) == 2 and parts[1]:
                company = parts[1]
        if company and (not lead.get("company") or not lead.get("description")):
            conn.execute(
                "UPDATE leads SET company = COALESCE(company, ?), description = COALESCE(description, ?), updated_at = ? WHERE id = ?",
                (company, company, now, lid),
            )
        note = (lead.get("note") or "").strip() or None
        website = (lead.get("url") or "").strip() or None
        category = (lead.get("niche") or "").strip() or None

        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, telegram_user_id, username, name,
                phone, company, note, website, category, current_step, status,
                last_sent_at, error_text, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'pending', NULL, NULL, ?, ?)
            """,
            (
                campaign_id,
                lid,
                int(tg_id),
                username,
                name or username or phone or f"Лид #{lid}",
                phone,
                company,
                note,
                website,
                category,
                now,
                now,
            ),
        )
        seen_leads.add(lid)
        if tg_id:
            seen_tg_ids.add(int(tg_id))
        if username:
            seen_usernames.add(username.lower())
        if phone:
            seen_phones.add(phone)
        imported_count += 1

    if not is_vacancy_campaign(camp):
        conn.execute(
            """
            UPDATE campaigns
            SET status = CASE
                    WHEN status = 'completed' AND EXISTS (
                        SELECT 1 FROM campaign_recipients cr
                        WHERE cr.campaign_id = campaigns.id
                          AND cr.status IN ('pending', 'in_progress')
                    ) THEN 'running'
                    ELSE status
                END,
                updated_at = ?
            WHERE id = ?
            """,
            (now, campaign_id),
        )
    else:
        conn.execute("UPDATE campaigns SET updated_at = ? WHERE id = ?", (now, campaign_id))
    conn.commit()
    updated_campaign = get_campaign(conn, campaign_id)
    return {
        "imported_count": imported_count,
        "imported": imported_count,
        "skipped_count": skipped_count,
        "total_recipients": updated_campaign["total_recipients"],
        "campaign": updated_campaign,
    }


def _ensure_recipient_dialog(
    conn, account_id: int, rec: dict, now: str, provider: str | None = None
) -> dict:
    resolved_provider = (provider or _account_provider(conn, account_id) or "telegram").strip().lower()
    phone = (rec.get("phone") or "").strip() or None
    phone_digits = re.sub(r"\D", "", phone or "")
    if resolved_provider == "whatsapp":
        if phone_digits and len(phone_digits) >= 7:
            peer_id = int(phone_digits[-15:])
            if not phone.startswith("+"):
                phone = f"+{phone_digits}"
        elif rec.get("telegram_user_id"):
            peer_id = int(rec["telegram_user_id"])
        else:
            peer_id = 900000 + int(rec.get("lead_id") or rec["id"])
    else:
        peer_id = int(rec.get("telegram_user_id") or (900000 + int(rec.get("lead_id") or rec["id"])))

    username = _clean_handle(rec.get("username"))
    title = (rec.get("name") or "").strip()
    if rec.get("company") and rec["company"] not in title:
        title = f"{title} · {rec['company']}" if title else rec["company"]
    if not title:
        title = username or phone or str(peer_id)
    lead_id = rec.get("lead_id")

    conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, phone, provider,
            is_group, unread_count, last_from_peer, muted, lead_id,
            created_at, updated_at
        ) VALUES (?, 'user', ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?)
        ON CONFLICT(account_id, peer_type, peer_id) DO UPDATE SET
            username = COALESCE(excluded.username, dialogs.username),
            title = CASE WHEN dialogs.title IS NULL OR dialogs.title = '' THEN excluded.title ELSE dialogs.title END,
            phone = COALESCE(excluded.phone, dialogs.phone),
            provider = COALESCE(excluded.provider, dialogs.provider),
            lead_id = COALESCE(dialogs.lead_id, excluded.lead_id),
            updated_at = excluded.updated_at
        """,
        (account_id, peer_id, username, title, phone, resolved_provider, lead_id, now, now),
    )
    row = conn.execute(
        "SELECT * FROM dialogs WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?",
        (account_id, peer_id),
    ).fetchone()
    dlg = as_dict(row)
    if lead_id and dlg:
        conn.execute(
            "UPDATE leads SET dialog_id = ? WHERE id = ? AND dialog_id IS NULL",
            (dlg["id"], lead_id),
        )
    return dlg


async def prewarm_recipient_stories(
    client, peer_or_username: Any, reaction_emoticon: str = "🔥"
) -> dict:
    if client is None:
        return {"prewarmed": False, "stories_count": 0, "error": "client is None"}
    try:
        from telethon.tl import functions, types

        target_peer = peer_or_username
        if hasattr(client, "get_input_entity"):
            try:
                resolved = client.get_input_entity(peer_or_username)
                if asyncio.iscoroutine(resolved):
                    resolved = await resolved
                if resolved is not None:
                    target_peer = resolved
            except Exception:
                target_peer = peer_or_username

        res = await client(functions.stories.GetPeerStoriesRequest(peer=target_peer))
        stories_obj = getattr(res, "stories", None)
        if isinstance(stories_obj, (list, tuple)):
            stories_list = list(stories_obj)
        elif stories_obj is not None and hasattr(stories_obj, "stories"):
            stories_list = list(getattr(stories_obj, "stories") or [])
        elif isinstance(res, dict):
            raw_s = res.get("stories")
            stories_list = list(raw_s.get("stories") if isinstance(raw_s, dict) else (raw_s or []))
        else:
            stories_list = []

        valid_ids = []
        for s in stories_list:
            sid = s.get("id") if isinstance(s, dict) else getattr(s, "id", None)
            if sid is not None:
                try:
                    valid_ids.append(int(sid))
                except (TypeError, ValueError):
                    pass

        if not valid_ids:
            return {"prewarmed": False, "stories_count": 0, "error": "no_active_stories"}

        last_id = max(valid_ids)
        await client(functions.stories.ReadStoriesRequest(peer=target_peer, max_id=last_id))
        await client(
            functions.stories.SendReactionRequest(
                peer=target_peer,
                story_id=last_id,
                reaction=types.ReactionEmoji(emoticon=reaction_emoticon),
            )
        )
        return {
            "prewarmed": True,
            "stories_count": len(valid_ids),
            "story_id": last_id,
        }
    except Exception as e:
        return {"prewarmed": False, "stories_count": 0, "error": str(e)}


async def _resolve_telethon_client_for_prewarm(gateway, session_path: str):
    if gateway is None:
        return None
    if hasattr(gateway, "client") and gateway.client is not None:
        return gateway.client
    if hasattr(gateway, "_clients") and isinstance(gateway._clients, dict):
        cached = gateway._clients.get(session_path)
        if cached is not None:
            return cached
    if hasattr(gateway, "_open") and callable(gateway._open):
        try:
            opened = await gateway._open(session_path)
            if isinstance(opened, tuple) and len(opened) >= 1:
                return opened[0]
            return opened
        except Exception:
            return None
    if callable(gateway):
        return gateway
    return None


def _to_utc_aware(val: Any) -> datetime | None:
    if isinstance(val, datetime):
        return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
    if isinstance(val, str) and val.strip():
        parsed = _parse_iso_dt(val.strip())
        if parsed is not None:
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    return None


async def _tg_check_prior_chat_history(
    client,
    target_entity: Any,
    *,
    fallback_username: str | None = None,
    expected_outreach_steps: int = 0,
    first_outreach_at_iso: str | None = None,
    allow_older_outreach: bool = False,
    timeout_sec: float = 5.0,
) -> tuple[bool, str]:
    """Return (has_prior, reason) by inspecting live Telegram chat history before Step 1 or follow-ups."""
    if client is None or not hasattr(client, "get_messages"):
        return False, ""

    lim = 1 if expected_outreach_steps <= 0 else max(10, int(expected_outreach_steps) + 3)
    clean_fallback_u = str(fallback_username or "").strip().lstrip("@")

    async def _fetch(ent: Any, count: int):
        raw_call = client.get_messages(ent, limit=count)
        return await asyncio.wait_for(raw_call, timeout=timeout_sec) if asyncio.iscoroutine(raw_call) else raw_call

    _missing_user_tokens = (
        "no user has",
        "username not occupied",
        "usernamenotoccupied",
        "username invalid",
        "usernameinvalid",
        "nobody is using this username",
    )

    try:
        try:
            msgs = await _fetch(target_entity, lim)
        except Exception as first_exc:
            first_low = str(first_exc or "").casefold()
            if any(tok in first_low for tok in _missing_user_tokens):
                return False, ""
            if (
                clean_fallback_u
                and ("could not find the input entity" in first_low or "peeruser" in first_low)
                and str(target_entity).strip().lstrip("@").lower() != clean_fallback_u.lower()
            ):
                msgs = await _fetch(f"@{clean_fallback_u}", lim)
            else:
                raise
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.warning(
            "prior TG history check timed out after %.2fs for %s: %s",
            timeout_sec,
            target_entity,
            exc,
        )
        return False, "check_timeout"
    except Exception as exc:
        exc_low = str(exc or "").casefold()
        if any(tok in exc_low for tok in _missing_user_tokens):
            return False, ""
        logger.warning(
            "prior TG history check failed for %s: %s",
            target_entity,
            exc,
        )
        return False, "check_timeout"

    msg_list = list(msgs) if msgs else []
    if expected_outreach_steps <= 0:
        if (not allow_older_outreach) and len(msg_list) > 0:
            return True, "prior_tg_history"
        return False, ""

    first_dt = _to_utc_aware(first_outreach_at_iso)
    cutoff_dt = (first_dt - timedelta(minutes=10)) if first_dt is not None else None
    for m in msg_list:
        raw_out = m.get("out") if isinstance(m, Mapping) else getattr(m, "out", None)
        if raw_out is False:
            return True, "prior_tg_history"
        if not allow_older_outreach:
            raw_date = m.get("date") if isinstance(m, Mapping) else getattr(m, "date", None)
            msg_dt = _to_utc_aware(raw_date)
            if cutoff_dt is not None and msg_dt is not None and msg_dt < cutoff_dt:
                return True, "prior_tg_history"

    if (not allow_older_outreach) and len(msg_list) > int(expected_outreach_steps):
        return True, "prior_tg_history"
    return False, ""


_CLOUD_BACKUP_BG_TASK: asyncio.Task | None = None
_CLOUD_BACKUP_RERUN: bool = False


def _mark_cloud_persistence_dirty(conn, now_iso: str | None = None) -> None:
    """Commit checkpoint timestamp to kv_settings and schedule non-blocking cloud backup if R2 is configured."""
    global _CLOUD_BACKUP_BG_TASK, _CLOUD_BACKUP_RERUN
    ts = now_iso or utc_now()
    conn.execute(
        """
        INSERT INTO kv_settings (key, value, updated_at)
        VALUES ('cloud_persistence_dirty_at', ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (ts, ts),
    )
    conn.commit()
    from app.runtime_config import is_ephemeral_runtime

    if (
        is_ephemeral_runtime()
        or os.environ.get("CRMTG_SKIP_GLOBAL_DB_FALLBACK") == "1"
        or os.environ.get("CLOUD_BACKUP_ENABLED", "1").strip().lower() in ("0", "false", "no", "off")
    ):
        return
    try:
        from app.cloud_persistence import (
            DEFAULT_DB as CLOUD_DEFAULT_DB,
            _resolve_r2_config,
            backup_to_cloud,
            check_tg_runtime_lease_owned,
        )
        from app.main import should_enable_live_tg_runtime

        db_file = CLOUD_DEFAULT_DB
        has_explicit_db_file = False
        try:
            db_rows = conn.execute("PRAGMA database_list").fetchall()
            for r in db_rows:
                if str(r[1] or "") == "main" and str(r[2] or "").strip():
                    db_file = Path(str(r[2]))
                    has_explicit_db_file = True
                    break
        except Exception:
            pass
        canonical_db = Path(os.environ.get("CRMTG_DB") or CLOUD_DEFAULT_DB).resolve()
        if not has_explicit_db_file or db_file.resolve() != canonical_db:
            return
        if not _resolve_r2_config(conn):
            return
        if not should_enable_live_tg_runtime(conn, None):
            return

        loop = asyncio.get_running_loop()
        if _CLOUD_BACKUP_BG_TASK is not None and not _CLOUD_BACKUP_BG_TASK.done():
            _CLOUD_BACKUP_RERUN = True
            return

        async def _flush_worker(target_db: Path) -> None:
            global _CLOUD_BACKUP_RERUN
            while True:
                _CLOUD_BACKUP_RERUN = False
                await asyncio.sleep(0.5)
                try:
                    if await asyncio.to_thread(check_tg_runtime_lease_owned, None):
                        await asyncio.to_thread(backup_to_cloud, None, target_db)
                except Exception:
                    pass
                if not _CLOUD_BACKUP_RERUN:
                    break

        _CLOUD_BACKUP_BG_TASK = loop.create_task(_flush_worker(db_file))
    except Exception:
        pass


def _lookup_prior_outgoing_account(
    conn,
    *,
    clean_uname: str,
    real_peer_id: int | None,
    clean_phone: str,
    lead_id_val: int | None,
    required_account_id: int | None = None,
) -> int | None:
    """Return d.account_id of the most recent outgoing message to this recipient (or verify required_account_id)."""
    peer_str = str(real_peer_id) if real_peer_id is not None else ""
    if not (clean_uname or peer_str or clean_phone or lead_id_val is not None):
        return None
    if required_account_id is not None:
        row = conn.execute(
            """
            SELECT d.account_id
            FROM dialogs d
            JOIN messages m ON m.dialog_id = d.id
            WHERE d.account_id = ?
              AND m.direction = 'out'
              AND (
                  (? != '' AND lower(trim(coalesce(d.username, ''), '@')) = lower(?))
                  OR (? != '' AND d.peer_id = ?)
                  OR (? != '' AND coalesce(d.phone, '') = ?)
                  OR (? IS NOT NULL AND d.lead_id = ?)
              )
            ORDER BY m.sent_at DESC, m.id DESC
            LIMIT 1
            """,
            (
                int(required_account_id),
                clean_uname,
                clean_uname,
                peer_str,
                real_peer_id,
                clean_phone,
                clean_phone,
                lead_id_val,
                lead_id_val,
            ),
        ).fetchone()
        return int(row["account_id"]) if row is not None and row["account_id"] is not None else None

    row = conn.execute(
        """
        SELECT d.account_id
        FROM dialogs d
        JOIN messages m ON m.dialog_id = d.id
        WHERE m.direction = 'out'
          AND (
              (? != '' AND lower(trim(coalesce(d.username, ''), '@')) = lower(?))
              OR (? != '' AND d.peer_id = ?)
              OR (? != '' AND coalesce(d.phone, '') = ?)
              OR (? IS NOT NULL AND d.lead_id = ?)
          )
        ORDER BY m.sent_at DESC, m.id DESC
        LIMIT 1
        """,
        (
            clean_uname,
            clean_uname,
            peer_str,
            real_peer_id,
            clean_phone,
            clean_phone,
            lead_id_val,
            lead_id_val,
        ),
    ).fetchone()
    return int(row["account_id"]) if row is not None and row["account_id"] is not None else None


def heal_orphaned_followups_from_dead_accounts(conn, campaign_id: int | None = None) -> int:
    acc_map = {
        int(r["id"]): as_dict(r)
        for r in conn.execute("SELECT id, status, health, last_error FROM accounts").fetchall()
    }
    where_camp = "AND campaign_id = ?" if campaign_id is not None else ""
    params: tuple = (int(campaign_id),) if campaign_id is not None else ()
    rows = conn.execute(
        f"""
        SELECT id, campaign_id, current_step, sent_account_id, assigned_account_id,
               username, telegram_user_id, phone, lead_id
        FROM campaign_recipients
        WHERE status = 'in_progress'
          {where_camp}
        ORDER BY id
        """,
        params,
    ).fetchall()
    if not rows:
        return 0

    def _is_acc_permanently_dead(aid: int) -> bool:
        info = acc_map.get(aid)
        if info is None:
            return True
        return str(info.get("health") or "") in ("unauthorized", "banned")

    now = utc_now()
    closed_ids: list[int] = []
    for r in rows:
        pinned_aid = safe_int(r["sent_account_id"])
        if pinned_aid is None:
            clean_u = (_clean_handle(r["username"]) or "").lower()
            raw_tid = r["telegram_user_id"]
            real_pid = (
                int(raw_tid)
                if raw_tid is not None and not _is_synthetic_peer_id(raw_tid)
                else None
            )
            clean_p = str(r["phone"] or "").strip()
            lid_val = int(r["lead_id"]) if r["lead_id"] is not None else None
            pinned_aid = _lookup_prior_outgoing_account(
                conn,
                clean_uname=clean_u,
                real_peer_id=real_pid,
                clean_phone=clean_p,
                lead_id_val=lid_val,
            )
        if pinned_aid is None:
            cand_assigned = safe_int(r["assigned_account_id"])
            if cand_assigned is not None and _is_acc_permanently_dead(cand_assigned):
                pinned_aid = cand_assigned
        if pinned_aid is not None and _is_acc_permanently_dead(pinned_aid):
            closed_ids.append(int(r["id"]))

    if closed_ids:
        ph = ",".join("?" for _ in closed_ids)
        conn.execute(
            f"""
            UPDATE campaign_recipients
            SET status = 'completed',
                error_text = ?,
                updated_at = ?
            WHERE id IN ({ph})
            """,
            [ORPHAN_DEAD_ACCOUNT_ERROR, now, *closed_ids],
        )
        conn.commit()
    return len(closed_ids)


def _compute_paced_daily_allowance(
    conn,
    daily_limit: int,
    now_dt: datetime | None = None,
) -> int:
    lim = max(0, int(daily_limit or 0))
    if lim <= 1:
        return lim

    eff_now = now_dt if isinstance(now_dt, datetime) else _parse_iso_dt(utc_now())
    if eff_now is None:
        eff_now = datetime.now(timezone.utc)
    elif eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)

    sched = get_outreach_schedule(conn, now_dt=eff_now)
    tz_name = str(sched.get("timezone") or "UTC").strip() or "UTC"
    try:
        tz_obj = ZoneInfo(tz_name)
    except Exception:
        tz_obj = timezone.utc

    local_dt = eff_now.astimezone(tz_obj)
    day_key = WEEKDAY_KEYS[local_dt.weekday()]
    days = sched.get("days") if isinstance(sched.get("days"), dict) else DEFAULT_SCHEDULE_DAYS
    today_cfg = days.get(day_key) if isinstance(days.get(day_key), dict) else DEFAULT_SCHEDULE_DAYS[day_key]

    start_min = _parse_hhmm(str(today_cfg.get("start") or "09:00").strip(), 9 * 60)
    end_min = _parse_hhmm(str(today_cfg.get("end") or "18:00").strip(), 18 * 60)
    cur_min = local_dt.hour * 60 + local_dt.minute

    if start_min < end_min:
        window_minutes = max(1, end_min - start_min)
        elapsed_minutes = max(0, min(window_minutes, cur_min - start_min))
    else:
        window_minutes = max(1, (1440 - start_min) + end_min)
        raw_elapsed = (cur_min - start_min) if cur_min >= start_min else ((1440 - start_min) + cur_min)
        elapsed_minutes = max(0, min(window_minutes, raw_elapsed))

    if lim == 2 and elapsed_minutes >= 60:
        return 2
    return min(
        lim,
        max(1, math.ceil(lim * ((elapsed_minutes + 30) / window_minutes))),
    )


def _normalize_company_domain_key(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return ""
    if "://" in val:
        val = val.split("://", 1)[1]
    val = val.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()
    if ":" in val:
        val = val.split(":", 1)[0].strip()
    if val.startswith("www."):
        val = val[4:]
    return val


def _extract_valid_secondary_contact(
    sec: Mapping[str, Any],
    *,
    primary_username: str | None = None,
    primary_phone: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Return (provider, tg_username, phone_e164) when secondary_contact_json has valid TG or WA/phone."""
    raw_tg = str(
        sec.get("telegram_username") or sec.get("username") or sec.get("tg_username") or ""
    ).strip()
    tg_handle = _clean_handle(raw_tg)
    if tg_handle:
        tg_low = tg_handle.lower()
        if (
            len(tg_low) < 3
            or tg_low in ("none", "null", "n/a")
            or tg_low.endswith("_bot")
            or not re.fullmatch(r"[A-Za-z0-9_]{3,64}", tg_handle)
        ):
            tg_handle = None
        elif primary_username and tg_low == primary_username.strip().lstrip("@").lower():
            tg_handle = None

    raw_wa = str(sec.get("whatsapp") or sec.get("whatsapp_jid") or "").strip()
    raw_phone = str(sec.get("phone") or "").strip()
    phone_e164: str | None = None
    for cand in (raw_wa, raw_phone):
        if not cand:
            continue
        if "@s.whatsapp.net" in cand:
            cand = cand.split("@", 1)[0].split(":", 1)[0]
        digits = re.sub(r"\D+", "", cand)
        if 7 <= len(digits) <= 15:
            p_norm = f"+{digits}"
            prim_digits = re.sub(r"\D+", "", str(primary_phone or ""))
            if prim_digits and digits == prim_digits:
                continue
            phone_e164 = p_norm
            break

    if tg_handle:
        return "telegram", tg_handle, phone_e164
    if phone_e164:
        return "whatsapp", None, phone_e164
    return None, None, None


_GLOBAL_STOP_DNC_LEAD_STATUSES = frozenset(
    {
        "lost",
        "won",
        "on_hold",
        "disqualified",
        "dnc",
        "unsubscribed",
        "bounced",
        "cancelled",
        "do_not_contact",
        "call_booked",
        "call_scheduled",
        "replied",
    }
)
_GLOBAL_STOP_DNC_AIRTABLE_STATUSES = frozenset(
    {
        "cancelled",
        "lost",
        "do not contact",
        "dnc",
        "signed",
        "call scheduled",
        "on hold",
    }
)
_GLOBAL_STOP_EVENT_TYPES = frozenset(
    {"global_reply_stop", "email_unsubscribe", "email_bounce", "dnc", "call_booked"}
)


def _table_exists_outreach(conn, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _check_recipient_global_stop_or_dnc(
    conn, rec: Mapping[str, Any]
) -> tuple[bool, str]:
    """Honor global_channel_stops, DNC/won/lost/call_booked statuses, and stop lead_events before any outreach step."""
    if conn is None or not isinstance(rec, Mapping):
        return False, ""

    if safe_int(rec.get("do_not_contact"), 0) == 1:
        return True, "lead_do_not_contact"
    raw_lead_status = str(rec.get("lead_status") or "").strip().lower()
    if raw_lead_status in _GLOBAL_STOP_DNC_LEAD_STATUSES:
        return True, f"lead_status:{raw_lead_status}"
    raw_at_status = str(rec.get("lead_airtable_status") or rec.get("airtable_status") or "").strip().lower()
    if raw_at_status in _GLOBAL_STOP_DNC_AIRTABLE_STATUSES:
        return True, f"airtable_status:{raw_at_status}"

    lead_id = safe_int(rec.get("lead_id"))
    clean_uname = clean_tg_username_lookup(rec.get("username")) if rec.get("username") else ""
    raw_phone = str(rec.get("phone") or "").strip()
    norm_phone_digits = re.sub(r"\D+", "", raw_phone)
    norm_phone_digits = norm_phone_digits if len(norm_phone_digits) >= 7 else ""

    extra_obj: dict[str, Any] = {}
    raw_extra = rec.get("extra_json")
    if isinstance(raw_extra, Mapping):
        extra_obj = dict(raw_extra)
    elif isinstance(raw_extra, str) and raw_extra.strip():
        try:
            parsed_extra = json.loads(raw_extra)
            if isinstance(parsed_extra, dict):
                extra_obj = parsed_extra
        except ValueError as json_exc:
            logger.debug("Invalid extra_json in global stop check: %s", json_exc)

    raw_email = (
        str(rec.get("lead_email") or rec.get("email") or extra_obj.get("email") or "")
        .strip()
        .lower()
    )
    if raw_email.startswith("mailto:"):
        raw_email = raw_email[7:].strip()
    raw_x = (
        str(extra_obj.get("x_handle") or extra_obj.get("twitter_handle") or rec.get("x_handle") or "")
        .strip()
        .lstrip("@")
        .lower()
    )

    raw_domain = _normalize_stop_domain(
        rec.get("company_domain") or extra_obj.get("company_domain"),
        raw_email,
        rec.get("website") or rec.get("url") or extra_obj.get("website"),
    )

    if _table_exists_outreach(conn, "global_channel_stops"):
        gcs_cols = _table_columns_set(conn, "global_channel_stops")
        raw_linkedin = _normalize_stop_linkedin_url(
            rec.get("linkedin_url")
            or rec.get("manual_action_url")
            or extra_obj.get("linkedin_url")
            or rec.get("website")
            or rec.get("url")
        )
        if lead_id is not None and (not raw_domain or not raw_linkedin) and _table_exists_outreach(conn, "leads"):
            lcols_stop = _table_columns_set(conn, "leads")
            sel_stop = ["email", "url"]
            if "company_domain" in lcols_stop:
                sel_stop.append("company_domain")
            if "manual_action_url" in lcols_stop:
                sel_stop.append("manual_action_url")
            if "linkedin_url" in lcols_stop:
                sel_stop.append("linkedin_url")
            lstop_row = conn.execute(
                f"SELECT {', '.join(sel_stop)} FROM leads WHERE id = ? LIMIT 1",
                (lead_id,),
            ).fetchone()
            if lstop_row is not None:
                lstop = as_dict(lstop_row)
                if not raw_domain:
                    raw_domain = _normalize_stop_domain(
                        lstop.get("company_domain"),
                        lstop.get("email"),
                        lstop.get("url"),
                    )
                if not raw_linkedin:
                    raw_linkedin = _normalize_stop_linkedin_url(
                        lstop.get("linkedin_url") or lstop.get("manual_action_url") or lstop.get("url")
                    )

        clauses: list[str] = []
        params: list[Any] = []
        if lead_id is not None:
            clauses.append("lead_id = ?")
            params.append(lead_id)
        if raw_email:
            clauses.append("lower(COALESCE(email, '')) = ?")
            params.append(raw_email)
        if clean_uname:
            clauses.append("lower(trim(COALESCE(username, ''), '@')) = ?")
            params.append(clean_uname)
        if norm_phone_digits:
            clauses.append(
                "replace(replace(replace(replace(COALESCE(phone, ''), '+', ''), ' ', ''), '-', ''), '(', '') LIKE ?"
            )
            params.append(f"%{norm_phone_digits}")
        if raw_x:
            clauses.append("lower(trim(COALESCE(x_handle, ''), '@')) = ?")
            params.append(raw_x)
        if "company_domain" in gcs_cols and raw_domain:
            clauses.append("lower(COALESCE(company_domain, '')) = ?")
            params.append(raw_domain)
        if "linkedin_url" in gcs_cols and raw_linkedin:
            clauses.append("lower(COALESCE(linkedin_url, '')) = ?")
            params.append(raw_linkedin)
        if clauses:
            srow = conn.execute(
                f"SELECT source_channel, reason FROM global_channel_stops WHERE {' OR '.join(clauses)} ORDER BY id DESC LIMIT 1",
                params,
            ).fetchone()
            if srow is not None:
                return True, f"global_stop:{srow['source_channel']}:{srow['reason']}"

    if lead_id is not None and _table_exists_outreach(conn, "lead_events"):
        ph = ",".join("?" for _ in _GLOBAL_STOP_EVENT_TYPES)
        ev = conn.execute(
            f"SELECT event_type FROM lead_events WHERE lead_id = ? AND event_type IN ({ph}) ORDER BY id DESC LIMIT 1",
            (lead_id, *sorted(_GLOBAL_STOP_EVENT_TYPES)),
        ).fetchone()
        if ev is not None:
            return True, f"lead_event:{ev['event_type']}"

    if _table_exists_outreach(conn, "leads"):
        lcols = _table_columns_set(conn, "leads")
        at_sel = ", airtable_status" if "airtable_status" in lcols else ", NULL AS airtable_status"
        dnc_sel = ", do_not_contact" if "do_not_contact" in lcols else ", 0 AS do_not_contact"
        l_clauses: list[str] = []
        l_params: list[Any] = []
        if lead_id is not None:
            l_clauses.append("id = ?")
            l_params.append(lead_id)
        if raw_email:
            l_clauses.append("lower(COALESCE(email, '')) = ?")
            l_params.append(raw_email)
        if clean_uname:
            l_clauses.append(f"{sql_norm_tg_username_expr('username')} = ?")
            l_params.append(clean_uname)
        if norm_phone_digits:
            l_clauses.append(
                "replace(replace(replace(COALESCE(phone, ''), '+', ''), ' ', ''), '-', '') = ?"
            )
            l_params.append(norm_phone_digits)
        if l_clauses:
            lrows = conn.execute(
                f"SELECT id, status{at_sel}{dnc_sel} FROM leads WHERE {' OR '.join(l_clauses)} LIMIT 5",
                l_params,
            ).fetchall()
            for lrow in lrows:
                if safe_int(lrow["do_not_contact"], 0) == 1:
                    return True, "lead_do_not_contact"
                st = str(lrow["status"] or "").strip().lower()
                if st in _GLOBAL_STOP_DNC_LEAD_STATUSES:
                    return True, f"lead_status:{st}"
                at = str(lrow["airtable_status"] or "").strip().lower()
                if at in _GLOBAL_STOP_DNC_AIRTABLE_STATUSES:
                    return True, f"airtable_status:{at}"
                if lead_id is None and _table_exists_outreach(conn, "lead_events"):
                    ph = ",".join("?" for _ in _GLOBAL_STOP_EVENT_TYPES)
                    ev = conn.execute(
                        f"SELECT event_type FROM lead_events WHERE lead_id = ? AND event_type IN ({ph}) ORDER BY id DESC LIMIT 1",
                        (int(lrow["id"]), *sorted(_GLOBAL_STOP_EVENT_TYPES)),
                    ).fetchone()
                    if ev is not None:
                        return True, f"lead_event:{ev['event_type']}"
        if raw_domain and "company_domain" in lcols:
            dom_conds = ["lower(COALESCE(status, '')) IN ('won', 'call_booked', 'call_scheduled', 'on_hold', 'disqualified')"]
            if "do_not_contact" in lcols:
                dom_conds.append("COALESCE(do_not_contact, 0) = 1")
            if "airtable_status" in lcols:
                dom_conds.append("lower(COALESCE(airtable_status, '')) IN ('signed', 'call scheduled', 'on hold')")
            drow = conn.execute(
                f"SELECT id, status{at_sel}{dnc_sel} FROM leads WHERE lower(COALESCE(company_domain, '')) = ? AND ({' OR '.join(dom_conds)}) LIMIT 1",
                (raw_domain,),
            ).fetchone()
            if drow is not None:
                if safe_int(drow["do_not_contact"], 0) == 1:
                    return True, f"company_domain_dnc:{raw_domain}"
                dst = str(drow["status"] or "").strip().lower()
                if dst in _GLOBAL_STOP_DNC_LEAD_STATUSES:
                    return True, f"company_domain_status:{dst}:{raw_domain}"
                dat = str(drow["airtable_status"] or "").strip().lower()
                if dat in _GLOBAL_STOP_DNC_AIRTABLE_STATUSES:
                    return True, f"company_domain_airtable:{dat}:{raw_domain}"
    return False, ""


def _lead_has_any_reply(
    conn,
    *,
    lead_id: int,
    lead_status: str | None,
    primary_username: str | None,
    primary_phone: str | None,
    since_iso: str | None,
) -> bool:
    if str(lead_status or "").strip().lower() in (
        "talking",
        "won",
        "lost",
        "dnc",
        "unsubscribed",
        "bounced",
        "cancelled",
        "do_not_contact",
        "call_scheduled",
        "call_booked",
        "replied",
        "on_hold",
    ):
        return True
    stopped_globally, _ = _check_recipient_global_stop_or_dnc(
        conn,
        {
            "lead_id": lead_id,
            "lead_status": lead_status,
            "username": primary_username,
            "phone": primary_phone,
        },
    )
    if stopped_globally:
        return True
    rep_cr = conn.execute(
        "SELECT 1 FROM campaign_recipients WHERE lead_id = ? AND status = 'replied' LIMIT 1",
        (lead_id,),
    ).fetchone()
    if rep_cr is not None:
        return True
    try:
        rep_ev = conn.execute(
            "SELECT 1 FROM lead_events WHERE lead_id = ? AND event_type = 'reply_received' LIMIT 1",
            (lead_id,),
        ).fetchone()
        if rep_ev is not None:
            return True
    except sqlite3.Error as exc:
        logger.debug("lead_events reply check skipped: %s", exc)
    clean_u = (_clean_handle(primary_username) or "").lower()
    norm_digits = re.sub(r"\D+", "", str(primary_phone or ""))
    norm_digits = norm_digits if len(norm_digits) >= 7 else ""
    dlg_rows = conn.execute(
        """
        SELECT d.id, d.last_from_peer
        FROM dialogs d
        WHERE d.lead_id = ?
           OR (? != '' AND lower(trim(coalesce(d.username, ''), '@')) = ?)
           OR (? != '' AND replace(replace(replace(coalesce(d.phone, ''), '+', ''), ' ', ''), '-', '') = ?)
        """,
        (lead_id, clean_u, clean_u, norm_digits, norm_digits),
    ).fetchall()
    for d in dlg_rows:
        if int(d["last_from_peer"] or 0) == 1:
            return True
        in_row = conn.execute(
            """
            SELECT 1 FROM messages
            WHERE dialog_id = ? AND direction = 'in'
              AND (? = '' OR sent_at >= ?)
            LIMIT 1
            """,
            (int(d["id"]), since_iso or "", since_iso or ""),
        ).fetchone()
        if in_row is not None:
            return True
    return False


def _campaign_supports_provider(conn, camp: Mapping[str, Any], target_provider: str) -> bool:
    acc_ids = _parse_account_ids(camp.get("account_id"), camp.get("account_ids_json"))
    if acc_ids:
        provs = {_account_provider(conn, aid) for aid in acc_ids}
        return target_provider in provs
    is_wa = is_whatsapp_campaign(camp)
    return (target_provider == "whatsapp") if is_wa else (target_provider == "telegram")


def _select_secondary_target_campaign(
    conn,
    *,
    primary_campaign_id: int,
    sec_provider: str,
    lead_language: str,
) -> dict[str, Any]:
    primary_row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (primary_campaign_id,)).fetchone()
    primary_camp = as_dict(primary_row) if primary_row is not None else {"id": primary_campaign_id, "name": ""}
    if _campaign_supports_provider(conn, primary_camp, sec_provider):
        return primary_camp
    all_camps = [as_dict(r) for r in conn.execute("SELECT * FROM campaigns ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END, id ASC").fetchall()]
    for cand in all_camps:
        if str(cand.get("segment") or "").strip().lower() != "whale":
            continue
        cand_lang = str(cand.get("language") or "en").strip().lower()
        if cand_lang != (lead_language or "en").lower():
            continue
        if _campaign_supports_provider(conn, cand, sec_provider):
            return cand
    return primary_camp


def promote_due_secondary_contacts(conn, *, now: str | None = None) -> int:
    """Promote 2nd decision makers for silent Whale leads >=6 days after Step 2 (once per company_domain)."""
    lead_cols = _table_columns_set(conn, "leads")
    if "secondary_contact_json" not in lead_cols or "segment" not in lead_cols:
        return 0
    try:
        from app.events import ensure_events_table

        ensure_events_table(conn)
    except Exception as exc:
        logger.debug("ensure_events_table failed in promote_due_secondary_contacts: %s", exc)

    eff_now_dt = _parse_iso_dt(now) if now else _parse_iso_dt(utc_now())
    if eff_now_dt is None:
        eff_now_dt = datetime.now(timezone.utc)
    eff_now_iso = eff_now_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Build existing promoted company_domain / lead_id index from lead_events
    promoted_lead_ids: set[int] = set()
    promoted_domains: set[str] = set()
    stopped_lead_ids: set[int] = set()
    stopped_domains: set[str] = set()
    if _table_exists_outreach(conn, "global_channel_stops"):
        gcs_cols_sec = _table_columns_set(conn, "global_channel_stops")
        dom_col_sec = "company_domain" if "company_domain" in gcs_cols_sec else "'' AS company_domain"
        for gsr in conn.execute(f"SELECT lead_id, {dom_col_sec} FROM global_channel_stops").fetchall():
            if gsr["lead_id"] is not None:
                stopped_lead_ids.add(int(gsr["lead_id"]))
            gs_dom = _normalize_stop_domain(gsr["company_domain"], None, None)
            if gs_dom:
                stopped_domains.add(gs_dom)
    try:
        has_domain_col = "company_domain" in lead_cols
        sel_domain = ", l.company_domain AS lead_domain, l.url AS lead_url" if has_domain_col else ", '' AS lead_domain, l.url AS lead_url"
        ev_rows = conn.execute(
            f"""
            SELECT le.lead_id, le.meta_json{sel_domain}
            FROM lead_events le
            LEFT JOIN leads l ON l.id = le.lead_id
            WHERE le.event_type = 'secondary_dm_promoted'
            """
        ).fetchall()
        for er in ev_rows:
            if er["lead_id"] is not None:
                promoted_lead_ids.add(int(er["lead_id"]))
            dom_from_lead = _normalize_company_domain_key(er["lead_domain"] or er["lead_url"])
            if dom_from_lead:
                promoted_domains.add(dom_from_lead)
            if er["meta_json"]:
                try:
                    meta_obj = json.loads(str(er["meta_json"]))
                    if isinstance(meta_obj, dict):
                        dom_meta = _normalize_company_domain_key(meta_obj.get("company_domain"))
                        if dom_meta:
                            promoted_domains.add(dom_meta)
                except ValueError as exc:
                    logger.debug("Bad meta_json in secondary_dm_promoted: %s", exc)
    except sqlite3.Error as exc:
        logger.debug("lead_events lookup error in promote_due_secondary_contacts: %s", exc)

    whale_rows = conn.execute(
        """
        SELECT l.*
        FROM leads l
        WHERE lower(COALESCE(l.segment, '')) = 'whale'
          AND COALESCE(trim(l.secondary_contact_json), '') != ''
        ORDER BY l.id ASC
        """
    ).fetchall()

    promoted_count = 0
    for lrow in whale_rows:
        lead = as_dict(lrow)
        primary_lid = int(lead["id"])
        if primary_lid in promoted_lead_ids or primary_lid in stopped_lead_ids:
            continue

        cr_rows = conn.execute(
            """
            SELECT * FROM campaign_recipients
            WHERE lead_id = ?
            ORDER BY current_step DESC, COALESCE(last_sent_at, '') DESC, id DESC
            """,
            (primary_lid,),
        ).fetchall()
        if not cr_rows:
            continue
        cr_dicts = [as_dict(r) for r in cr_rows]
        if any(str(r.get("status") or "").strip().lower() == "replied" for r in cr_dicts):
            continue
        best_cr = next((r for r in cr_dicts if int(r.get("current_step") or 0) >= 2), None)
        if best_cr is None:
            continue

        earliest_cr_iso = min(
            (str(r.get("created_at") or "") for r in cr_dicts if r.get("created_at")),
            default="",
        )
        if _lead_has_any_reply(
            conn,
            lead_id=primary_lid,
            lead_status=lead.get("status"),
            primary_username=lead.get("username") or best_cr.get("username"),
            primary_phone=lead.get("phone") or best_cr.get("phone"),
            since_iso=earliest_cr_iso,
        ):
            continue

        try:
            sec_raw = json.loads(str(lead["secondary_contact_json"]))
        except (ValueError, TypeError):
            continue
        if not isinstance(sec_raw, dict):
            continue

        raw_days = sec_raw.get("fallback_after_days")
        try:
            fallback_days = float(raw_days) if raw_days is not None and float(raw_days) > 0 else 6.0
        except (ValueError, TypeError):
            fallback_days = 6.0

        last_sent_iso = str(best_cr.get("last_sent_at") or lead.get("last_contacted") or "").strip()
        last_sent_dt = _parse_iso_dt(last_sent_iso)
        if last_sent_dt is None:
            continue
        if (eff_now_dt - last_sent_dt) < timedelta(days=fallback_days):
            continue

        norm_domain = _normalize_stop_domain(
            lead.get("company_domain"),
            lead.get("email"),
            lead.get("url") or best_cr.get("website"),
        ) or _normalize_company_domain_key(
            lead.get("company_domain") or lead.get("url") or best_cr.get("website")
        )
        if norm_domain and (norm_domain in promoted_domains or norm_domain in stopped_domains):
            continue

        sec_provider, sec_tg, sec_phone = _extract_valid_secondary_contact(
            sec_raw,
            primary_username=lead.get("username") or best_cr.get("username"),
            primary_phone=lead.get("phone") or best_cr.get("phone"),
        )
        if not sec_provider or (not sec_tg and not sec_phone):
            continue

        lead_lang = str(lead.get("language") or "en").strip().lower() or "en"
        target_camp = _select_secondary_target_campaign(
            conn,
            primary_campaign_id=int(best_cr["campaign_id"]),
            sec_provider=sec_provider,
            lead_language=lead_lang,
        )
        target_cid = int(target_camp["id"])

        # Resolve or create secondary lead row
        existing_sec = None
        if sec_tg:
            existing_sec = conn.execute(
                "SELECT * FROM leads WHERE lower(username) = lower(?) ORDER BY id ASC LIMIT 1",
                (sec_tg,),
            ).fetchone()
        if existing_sec is None and sec_phone:
            sec_digits = re.sub(r"\D+", "", sec_phone)
            existing_sec = conn.execute(
                "SELECT * FROM leads WHERE replace(replace(replace(coalesce(phone, ''), '+', ''), ' ', ''), '-', '') = ? ORDER BY id ASC LIMIT 1",
                (sec_digits,),
            ).fetchone()

        sec_name = str(sec_raw.get("name") or sec_raw.get("founder_name") or "").strip() or (
            f"@{sec_tg}" if sec_tg else sec_phone
        )
        sec_role = str(sec_raw.get("role") or sec_raw.get("role_title") or sec_raw.get("title") or "2nd DM").strip()
        company_name = lead.get("company") or best_cr.get("company")
        sec_note = f"2nd DM ({sec_role}): fallback after primary lead #{primary_lid}"
        if existing_sec is not None:
            sec_lead_id = int(existing_sec["id"])
        else:
            ins_cols = [
                "username",
                "name",
                "phone",
                "status",
                "note",
                "created_at",
                "updated_at",
                "url",
                "provider",
                "company",
                "niche",
                "lead_source",
            ]
            ins_vals: list[Any] = [
                sec_tg,
                sec_name,
                sec_phone,
                "new",
                sec_note,
                eff_now_iso,
                eff_now_iso,
                lead.get("url") or best_cr.get("website"),
                sec_provider,
                company_name,
                lead.get("niche") or best_cr.get("category"),
                lead.get("lead_source") or "secondary_dm",
            ]
            for opt_col, opt_val in (
                ("segment", "whale"),
                ("language", lead_lang),
                ("exclude_from_airtable", int(lead.get("exclude_from_airtable") or 0)),
                ("company_domain", norm_domain or None),
                ("pool_usd", lead.get("pool_usd")),
            ):
                if opt_col in lead_cols:
                    ins_cols.append(opt_col)
                    ins_vals.append(opt_val)
            col_sql = ", ".join(ins_cols)
            ph_sql = ", ".join("?" for _ in ins_cols)
            cur_sec = conn.execute(f"INSERT INTO leads ({col_sql}) VALUES ({ph_sql})", tuple(ins_vals))
            sec_lead_id = int(cur_sec.lastrowid)

        # Ensure not already enrolled in target campaign
        dup_rec = conn.execute(
            """
            SELECT 1 FROM campaign_recipients
            WHERE campaign_id = ?
              AND (
                  lead_id = ?
                  OR (? IS NOT NULL AND lower(username) = lower(?))
                  OR (? IS NOT NULL AND phone = ?)
              )
            LIMIT 1
            """,
            (target_cid, sec_lead_id, sec_tg, sec_tg, sec_phone, sec_phone),
        ).fetchone()
        if dup_rec is None:
            s1_txt = None
            s2_txt = None
            s3_txt = None
            try:
                from leadgen.outreach_copy import build_outreach_sequence

                raw_t_prof = str(target_camp.get("copy_profile") or "").strip().lower()
                eff_t_prof = "whale_mass" if raw_t_prof in ("", "default") else raw_t_prof
                seq = build_outreach_sequence(
                    {
                        "name": sec_name,
                        "company": company_name or "",
                        "website": lead.get("url") or best_cr.get("website") or "",
                        "category": lead.get("niche") or best_cr.get("category") or "",
                        "their_angle": best_cr.get("their_angle") or lead.get("note") or "",
                        "source": lead.get("lead_source") or "",
                        "pool_usd": lead.get("pool_usd"),
                        "segment": "whale",
                        "language": lead_lang,
                    },
                    copy_profile=eff_t_prof,
                    segment="whale",
                    language=str(target_camp.get("language") or lead_lang),
                    provider=sec_provider,
                    custom_step_templates=target_camp.get("custom_step_templates_json"),
                )
                s1_txt = seq.step1_text or None
                s2_txt = seq.step2_text or None
                s3_txt = seq.step3_text or None
            except Exception as exc:
                logger.debug("build_outreach_sequence skipped in promote_due_secondary_contacts: %s", exc)

            sec_tg_id: int | None = None
            if sec_provider == "whatsapp" and sec_phone:
                digits = re.sub(r"\D+", "", sec_phone)
                if len(digits) >= 7:
                    sec_tg_id = int(digits[-15:])

            conn.execute(
                """
                INSERT INTO campaign_recipients (
                    campaign_id, lead_id, telegram_user_id, username, name, phone,
                    company, note, website, category, their_angle,
                    step1_text, step2_text, step3_text,
                    current_step, status, last_sent_at, error_text, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'pending', NULL, NULL, ?, ?)
                """,
                (
                    target_cid,
                    sec_lead_id,
                    sec_tg_id,
                    sec_tg,
                    sec_name,
                    sec_phone,
                    company_name,
                    sec_note,
                    lead.get("url") or best_cr.get("website"),
                    lead.get("niche") or best_cr.get("category"),
                    best_cr.get("their_angle"),
                    s1_txt,
                    s2_txt,
                    s3_txt,
                    eff_now_iso,
                    eff_now_iso,
                ),
            )

        _record_lead_event_safe(
            conn,
            lead_id=primary_lid,
            event_type="secondary_dm_promoted",
            title=f"Активирован 2-й ЛПР ({sec_name}) через {sec_provider}",
            meta={
                "company_domain": norm_domain,
                "primary_lead_id": primary_lid,
                "secondary_lead_id": sec_lead_id,
                "campaign_id": target_cid,
                "provider": sec_provider,
                "telegram_username": sec_tg,
                "phone": sec_phone,
            },
            now=eff_now_iso,
        )
        conn.commit()
        promoted_lead_ids.add(primary_lid)
        if norm_domain:
            promoted_domains.add(norm_domain)
        promoted_count += 1

    return promoted_count


async def run_campaign_batch(
    conn,
    campaign_id: int,
    gateway=None,
    max_send: int | None = None,
    respect_delays: bool = False,
    wa_gateway=None,
    jitter_range: tuple[float, float] | None = None,
    dry_run: bool = False,
    pace_across_schedule: bool = False,
    now_dt: datetime | None = None,
) -> dict:
    if dry_run:
        return preview_outreach_batch(
            conn,
            campaign_id,
            max_send=max_send,
            respect_delays=respect_delays,
            strict=True,
        )
    async with get_db_outreach_lock(conn):
        def _prepare_batch():
            heal_transient_failed_recipients(conn, int(campaign_id))
            heal_orphaned_followups_from_dead_accounts(conn, int(campaign_id))
            camp_local = get_campaign(conn, campaign_id)
            pool_violations = find_vacancy_account_pool_violations(conn, int(campaign_id), camp=camp_local)
            if pool_violations:
                raise ValueError("; ".join(v["message"] for v in pool_violations))
            account_ids_local = camp_local.get("account_ids") or []
            if not account_ids_local:
                raise ValueError("Выберите хотя бы один подключённый аккаунт для рассылки")
            return camp_local, account_ids_local

        camp, account_ids = await _run_db_off_loop(conn, _prepare_batch)

        eff_now_dt = now_dt if isinstance(now_dt, datetime) else _parse_iso_dt(utc_now())
        if eff_now_dt is None:
            eff_now_dt = datetime.now(timezone.utc)
        elif eff_now_dt.tzinfo is None:
            eff_now_dt = eff_now_dt.replace(tzinfo=timezone.utc)

        connected_states = []
        for order_idx, aid in enumerate(account_ids):
            try:
                acc_raw = load_account(conn, int(aid))
            except LookupError:
                continue
            eligible_init, elig_reason = is_account_eligible_for_outreach(acc_raw, allow_spambot_warm=True)
            if not eligible_init:
                continue
            acc_id_int = int(acc_raw["id"])
            health_val = str(acc_raw.get("health") or "active").strip().lower()
            is_spambot_warm_only = elig_reason == "spambot_warm_only"
            acc_sess_path = str(acc_raw.get("session_path") or "")
            if (
                is_spambot_warm_only
                and gateway is not None
                and hasattr(gateway, "probe_spambot")
                and not acc_sess_path.startswith("data/sessions/demo")
                and str(acc_raw.get("provider") or "telegram").strip().lower() == "telegram"
            ):
                should_reprobe = _should_probe_frozen_spambot(
                    conn,
                    acc_id_int,
                    acc_sess_path,
                    acc_raw.get("last_error"),
                    eff_now=eff_now_dt,
                )
                if should_reprobe:
                    set_spambot_last_probe_ts(conn, acc_id_int, eff_now_dt.timestamp())
                    try:
                        sb_res = await _call_probe_spambot(
                            gateway, acc_sess_path, now_utc=eff_now_dt
                        )
                    except Exception as sb_exc:
                        logger.debug("Pre-batch @SpamBot probe skipped for acc=%s: %s", acc_id_int, sb_exc)
                        _SPAMBOT_PROBE_CACHE[_spambot_cache_key(conn, acc_id_int, acc_sess_path)] = (
                            time.monotonic() - (_SPAMBOT_WARM_RECHECK_SEC - _SPAMBOT_UNKNOWN_COOLDOWN_SEC),
                            {"ok": False, "limited": None},
                        )
                        set_spambot_probe_backoff_until(
                            conn, acc_id_int, eff_now_dt.timestamp() + _SPAMBOT_UNKNOWN_COOLDOWN_SEC
                        )
                    else:
                        _apply_frozen_spambot_probe_outcome(
                            conn, acc_id_int, acc_sess_path, sb_res, eff_now=eff_now_dt
                        )
                        if sb_res.get("limited") is False and sb_res.get("ok") is not False:
                            acc_raw["health"] = "active"
                            acc_raw["last_error"] = None
                            health_val = "active"
                            is_spambot_warm_only = False
            eligible_final, _ = is_account_eligible_for_outreach(acc_raw, allow_spambot_warm=True)
            if not eligible_final:
                continue
            acc_pub = public_account(acc_raw)
            acc_daily_lim = int(acc_pub["daily_limit"])
            global_sent_today = get_account_global_sent_today(conn, acc_id_int, acc_raw=acc_raw)
            acc_cd_until = get_account_cooldown_until(
                conn, acc_id_int, now_dt=eff_now_dt
            )
            acc_paced_lim = (
                _compute_paced_daily_allowance(conn, acc_daily_lim, now_dt=now_dt)
                if pace_across_schedule
                else acc_daily_lim
            )
            wa_last_cold_dt = None
            wa_cold_blocked = False
            cis_geo_blocked = False
            acc_prov_init = str(acc_pub.get("provider") or "telegram").strip().lower()
            if acc_prov_init == "telegram" and _is_cis_geo_restricted_campaign(conn, camp):
                camp_for_geo_init = camp if camp.get("block_cis_sim_for_en") else {**camp, "block_cis_sim_for_en": True}
                geo_ok_init, _geo_reason_init = _guard_is_account_geo_allowed_for_campaign(acc_raw, camp_for_geo_init)
                if not geo_ok_init:
                    cis_geo_blocked = True
            if acc_prov_init == "whatsapp":
                WA_MIN_COLD_INTERVAL_SECONDS = 480

                last_row = conn.execute(
                    """
                    SELECT MAX(ts) AS max_sent FROM (
                        SELECT MAX(last_sent_at) AS ts
                        FROM campaign_recipients
                        WHERE COALESCE(sent_account_id, assigned_account_id) = ?
                          AND COALESCE(current_step, 0) >= 1
                        UNION ALL
                        SELECT MAX(m.sent_at) AS ts
                        FROM messages m
                        JOIN dialogs d ON d.id = m.dialog_id
                        WHERE d.account_id = ?
                          AND m.direction = 'out'
                    )
                    """,
                    (acc_id_int, acc_id_int),
                ).fetchone()
                if last_row and last_row["max_sent"]:
                    wa_last_cold_dt = _parse_iso_dt(str(last_row["max_sent"]))
                    if (
                        wa_last_cold_dt is not None
                        and not str(acc_raw.get("session_path") or "").startswith("data/sessions/demo")
                        and os.environ.get("CRMTG_FORCE_NO_JITTER") != "1"
                        and (eff_now_dt - wa_last_cold_dt).total_seconds() < WA_MIN_COLD_INTERVAL_SECONDS
                    ):
                        wa_cold_blocked = True
            tg_last_cold_dt = None
            tg_cold_blocked = False
            if (
                acc_prov_init == "telegram"
                and pace_across_schedule
                and not str(acc_raw.get("session_path") or "").startswith("data/sessions/demo")
                and os.environ.get("CRMTG_FORCE_NO_JITTER") != "1"
            ):
                last_tg_row = conn.execute(
                    """
                    SELECT MAX(last_sent_at) AS max_sent
                    FROM campaign_recipients
                    WHERE COALESCE(sent_account_id, assigned_account_id) = ?
                      AND COALESCE(current_step, 0) >= 1
                      AND last_sent_at IS NOT NULL
                    """,
                    (acc_id_int,),
                ).fetchone()
                if last_tg_row and last_tg_row["max_sent"]:
                    raw_tg_last = str(last_tg_row["max_sent"])
                    tg_last_cold_dt = _parse_iso_dt(raw_tg_last)
                    if tg_last_cold_dt is not None:
                        req_gap_s = _tg_cold_interval_seconds(acc_id_int, raw_tg_last)
                        if (
                            req_gap_s > 0
                            and (eff_now_dt - tg_last_cold_dt).total_seconds() < req_gap_s
                        ):
                            tg_cold_blocked = True
            connected_states.append(
                {
                    "id": acc_id_int,
                    "order": order_idx,
                    "raw": acc_raw,
                    "daily_limit": acc_daily_lim,
                    "paced_limit": acc_paced_lim,
                    "sent_today": global_sent_today,
                    "sent_in_batch": 0,
                    "reserved_followups": 0,
                    "disabled": (acc_cd_until is not None) or is_spambot_warm_only,
                    "cooldown_until": acc_cd_until,
                    "spambot_warm_only": is_spambot_warm_only,
                    "cis_geo_blocked": cis_geo_blocked,
                    "wa_cold_blocked": wa_cold_blocked,
                    "wa_last_cold_dt": wa_last_cold_dt,
                    "tg_cold_blocked": tg_cold_blocked,
                    "tg_last_cold_dt": tg_last_cold_dt,
                }
            )

        if not connected_states:
            raise ValueError("Выберите хотя бы один подключённый аккаунт для рассылки")

        steps = camp.get("steps") or []
        if not steps:
            raise ValueError("Добавьте хотя бы один шаг сообщения в рассылку")

        has_in_progress_warm = bool(
            conn.execute(
                """
                SELECT 1 FROM campaign_recipients
                WHERE campaign_id = ?
                  AND status = 'in_progress'
                  AND current_step >= 1
                  AND current_step < ?
                LIMIT 1
                """,
                (campaign_id, len(steps)),
            ).fetchone()
        )
        total_account_remaining = sum(
            max(0, st["daily_limit"] - st["sent_today"]) for st in connected_states
        )
        cold_account_remaining = sum(
            max(0, st["daily_limit"] - st["sent_today"])
            for st in connected_states
            if not st.get("disabled")
            and not st.get("spambot_warm_only")
            and not st.get("cis_geo_blocked")
        )
        warm_account_remaining = sum(
            max(0, st["daily_limit"] - st["sent_today"])
            for st in connected_states
            if not st.get("disabled")
        )
        if total_account_remaining <= 0:
            first_limit = connected_states[0]["daily_limit"]
            raise ValueError(
                f"Достигнут суточный лимит аккаунта ({first_limit} сообщ./сутки)"
            )

        campaign_daily_limit = _coerce_outreach_daily_limit(camp.get("daily_limit"), 20)
        campaign_sent_today = int(camp.get("sent_today") or 0)
        campaign_remaining = max(0, campaign_daily_limit - campaign_sent_today)
        if campaign_remaining <= 0:
            raise ValueError(
                f"Достигнут суточный лимит рассылки ({campaign_daily_limit} сообщ./сутки)"
            )

        cap = int(max_send) if max_send is not None and int(max_send) > 0 else 500
        if pace_across_schedule:
            paced_campaign_limit = _compute_paced_daily_allowance(
                conn, campaign_daily_limit, now_dt=now_dt
            )
            paced_campaign_remaining = max(
                0, min(campaign_remaining, paced_campaign_limit - campaign_sent_today)
            )
            paced_account_remaining = sum(
                max(0, min(st["daily_limit"], st["paced_limit"]) - st["sent_today"])
                for st in connected_states
                if not st.get("disabled")
                and (
                    has_in_progress_warm
                    or (not st.get("spambot_warm_only") and not st.get("cis_geo_blocked"))
                )
            )
            effective_quota = min(paced_account_remaining, paced_campaign_remaining, cap)
        else:
            eligible_account_remaining = warm_account_remaining if has_in_progress_warm else cold_account_remaining
            effective_quota = min(eligible_account_remaining, campaign_remaining, cap)
        max_failed_in_batch = max(5, max(1, effective_quota) * 3)

        sent_count = 0
        failed_in_batch = 0
        sent_by_account: dict[str, int] = {}
        jitter_delays_ms: list[int] = []
        state_by_id = {st["id"]: st for st in connected_states}
        reserved_rec_to_acc: dict[int, tuple[int, int]] = {}
        camp_reserved_by_acc: dict[int, int] = {}

        def _resolve_verified_followup_acc(
            raw_sent_acc,
            clean_uname: str,
            real_peer_id: int | None,
            clean_phone: str,
            lead_id_val: int | None,
        ) -> tuple[int | None, bool]:
            if raw_sent_acc is not None:
                verified = _lookup_prior_outgoing_account(
                    conn,
                    clean_uname=clean_uname,
                    real_peer_id=real_peer_id,
                    clean_phone=clean_phone,
                    lead_id_val=lead_id_val,
                    required_account_id=int(raw_sent_acc),
                )
                if verified is not None:
                    return int(verified), False
            found = _lookup_prior_outgoing_account(
                conn,
                clean_uname=clean_uname,
                real_peer_id=real_peer_id,
                clean_phone=clean_phone,
                lead_id_val=lead_id_val,
            )
            if found is not None:
                return int(found), True
            return None, False

        def _norm_followup_text(raw: str | None) -> str:
            if not raw:
                return ""
            s = str(raw).replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
            return re.sub(r"\s+", " ", s.strip()).lower()

        def _check_followup_already_sent_or_not_due(
            rec_obj: dict,
            step_idx_val: int,
            rendered_val: str,
            clean_uname: str,
            real_peer_id: int | None,
            clean_phone: str,
            lead_id_val: int | None,
            now_val: str,
            today_iso_val: str,
            dialog_id_val: int | None = None,
        ) -> bool:
            """Return True if recipient follow-up was already sent (and synced) or is not yet due."""
            peer_str_val = str(real_peer_id) if real_peer_id is not None else ""
            raw_digits = re.sub(r"\D+", "", clean_phone)
            norm_phone_val = raw_digits if len(raw_digits) >= 7 else ""
            out_rows = conn.execute(
                """
                SELECT m.id, m.text, m.sent_at, d.account_id
                FROM dialogs d
                JOIN messages m ON m.dialog_id = d.id
                WHERE m.direction = 'out'
                  AND (
                      (? IS NOT NULL AND d.id = ?)
                      OR (? != '' AND lower(trim(coalesce(d.username, ''), '@')) = lower(?))
                      OR (? != '' AND d.peer_id = ?)
                      OR (? != '' AND replace(replace(replace(coalesce(d.phone, ''), '+', ''), ' ', ''), '-', '') = ?)
                      OR (? IS NOT NULL AND d.lead_id = ?)
                  )
                ORDER BY m.sent_at DESC, m.id DESC
                """,
                (
                    dialog_id_val,
                    dialog_id_val,
                    clean_uname,
                    clean_uname,
                    peer_str_val,
                    real_peer_id,
                    norm_phone_val,
                    norm_phone_val,
                    lead_id_val,
                    lead_id_val,
                ),
            ).fetchall()
            if not out_rows:
                return False

            matched_step_num: int | None = None
            matched_msg = None
            for cand_idx in range(len(steps) - 1, step_idx_val - 1, -1):
                cand_txt = (
                    rendered_val
                    if cand_idx == step_idx_val
                    else _render_step_text(
                        _attach_campaign_meta_to_step(steps[cand_idx], camp),
                        cand_idx,
                        rec_obj,
                        campaign_name=camp.get("name"),
                    )
                )
                cand_norm = _norm_followup_text(cand_txt)
                if not cand_norm:
                    continue
                hit = next(
                    (m for m in out_rows if _norm_followup_text(m["text"]) == cand_norm),
                    None,
                )
                if hit is not None:
                    matched_step_num = cand_idx + 1
                    matched_msg = hit
                    break

            if matched_step_num is not None and matched_msg is not None:
                synced_step = max(int(rec_obj.get("current_step") or 0), matched_step_num)
                synced_status = "completed" if synced_step >= len(steps) else "in_progress"
                dup_sent_at = str(matched_msg["sent_at"] or rec_obj.get("last_sent_at") or now_val)
                dup_acc = (
                    int(matched_msg["account_id"])
                    if matched_msg["account_id"] is not None
                    else rec_obj.get("sent_account_id")
                )
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET current_step = ?,
                        status = ?,
                        sent_account_id = COALESCE(sent_account_id, ?),
                        assigned_account_id = COALESCE(assigned_account_id, ?),
                        last_sent_at = ?,
                        error_text = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        synced_step,
                        synced_status,
                        dup_acc,
                        dup_acc,
                        dup_sent_at,
                        now_val,
                        rec_obj["id"],
                    ),
                )
                conn.commit()
                _mark_cloud_persistence_dirty(conn, now_val)
                _release_followup_reservation(int(rec_obj["id"]))
                if respect_delays and synced_status == "in_progress" and dup_acc is not None:
                    dup_slots = _count_followup_slots_due_today(
                        steps, synced_step, dup_sent_at, now_val, today_iso_val
                    )
                    _add_current_camp_reservation(int(rec_obj["id"]), int(dup_acc), dup_slots)
                return True

            prev_step_norms: set[str] = set()
            for prev_idx in range(0, min(step_idx_val, len(steps))):
                prev_txt = _render_step_text(
                    _attach_campaign_meta_to_step(steps[prev_idx], camp),
                    prev_idx,
                    rec_obj,
                    campaign_name=camp.get("name"),
                )
                p_norm = _norm_followup_text(prev_txt)
                if p_norm:
                    prev_step_norms.add(p_norm)
                raw_tmpl_norm = _norm_followup_text(steps[prev_idx].get("template_text"))
                if raw_tmpl_norm:
                    prev_step_norms.add(raw_tmpl_norm)

            latest_campaign_step_sent_at = max(
                (
                    str(m["sent_at"] or "")
                    for m in out_rows
                    if m["sent_at"] and _norm_followup_text(m["text"]) in prev_step_norms
                ),
                default="",
            )
            latest_out_sent_at = max(
                (str(m["sent_at"] or "") for m in out_rows if m["sent_at"]),
                default="",
            )
            cur_last_sent = str(rec_obj.get("last_sent_at") or "")
            if latest_campaign_step_sent_at and latest_campaign_step_sent_at > cur_last_sent:
                cur_last_sent = latest_campaign_step_sent_at
                rec_obj["last_sent_at"] = latest_campaign_step_sent_at
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET last_sent_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (latest_campaign_step_sent_at, now_val, rec_obj["id"]),
                )
                conn.commit()
                _mark_cloud_persistence_dirty(conn, now_val)
            effective_delay_base = max(cur_last_sent, latest_out_sent_at)
            if effective_delay_base and respect_delays:
                dh = int(steps[step_idx_val].get("delay_hours") or 0)
                if dh > 0:
                    due_iso_real = _add_hours_iso(effective_delay_base, dh)
                    if due_iso_real and due_iso_real > now_val:
                        _release_followup_reservation(int(rec_obj["id"]))
                        return True
            return False

        def _count_followup_slots_due_today(
            c_steps: list[dict],
            start_idx: int,
            base_sent_iso: str | None,
            now_iso_val: str,
            today_iso_val: str,
        ) -> int:
            if start_idx < 1 or start_idx >= len(c_steps):
                return 0
            cur_base = base_sent_iso
            slots = 0
            for idx in range(start_idx, len(c_steps)):
                dh = int(c_steps[idx].get("delay_hours") or 0)
                if cur_base and dh > 0:
                    due_at = _add_hours_iso(cur_base, dh)
                    if due_at and due_at[:10] > today_iso_val:
                        break
                    cur_base = due_at if (due_at and due_at > now_iso_val) else now_iso_val
                else:
                    cur_base = now_iso_val
                slots += 1
            return slots

        def _add_current_camp_reservation(rec_id: int, aid_int: int, slots: int) -> None:
            if slots <= 0 or aid_int not in state_by_id:
                return
            state_by_id[aid_int]["reserved_followups"] += slots
            reserved_rec_to_acc[int(rec_id)] = (aid_int, slots)
            camp_reserved_by_acc[aid_int] = camp_reserved_by_acc.get(aid_int, 0) + slots

        def _release_followup_reservation(rec_id: int) -> None:
            entry = reserved_rec_to_acc.pop(int(rec_id), None)
            if entry is None:
                return
            aid_int, slots = entry
            if aid_int in state_by_id:
                state_by_id[aid_int]["reserved_followups"] = max(
                    0, state_by_id[aid_int]["reserved_followups"] - slots
                )
            if camp_reserved_by_acc.get(aid_int, 0) > 0:
                camp_reserved_by_acc[aid_int] = max(0, camp_reserved_by_acc[aid_int] - slots)

        if respect_delays:
            now_boot = utc_now()
            today_iso = utc_today()
            steps_by_camp: dict[int, list[dict]] = {int(campaign_id): steps}
            other_allowed_accs: dict[int, set[int]] = {}
            other_remaining_cap: dict[int, int] = {}
            other_rows = conn.execute(
                "SELECT id, account_id, account_ids_json, daily_limit FROM campaigns WHERE status = 'running'"
            ).fetchall()
            active_cids = {int(campaign_id)}
            for orow in other_rows:
                ocid = int(orow["id"])
                active_cids.add(ocid)
                if ocid == int(campaign_id):
                    continue
                o_accs = _parse_account_ids(orow["account_id"], orow["account_ids_json"])
                _sync_campaign_replies(conn, ocid, o_accs[0] if len(o_accs) == 1 else None)
                other_allowed_accs[ocid] = set(int(x) for x in o_accs)
                o_sent_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM campaign_recipients WHERE campaign_id = ? AND COALESCE(last_sent_at, '') LIKE ?",
                    (ocid, f"{today_iso}%"),
                ).fetchone()
                o_sent = int(o_sent_row["cnt"] or 0)
                o_lim = _coerce_outreach_daily_limit(orow["daily_limit"], 20)
                other_remaining_cap[ocid] = min(
                    max(0, o_lim - o_sent), _followup_reserve_cap(o_lim)
                )
                steps_by_camp[ocid] = [
                    as_dict(sr)
                    for sr in conn.execute(
                        "SELECT * FROM campaign_steps WHERE campaign_id = ? ORDER BY step_order",
                        (ocid,),
                    ).fetchall()
                ]
            ph_active = ",".join("?" for _ in active_cids)
            inprog_rows = conn.execute(
                f"""
                SELECT id, campaign_id, current_step, last_sent_at, sent_account_id,
                       assigned_account_id, username, telegram_user_id, phone, lead_id
                FROM campaign_recipients
                WHERE campaign_id IN ({ph_active})
                  AND status = 'in_progress'
                ORDER BY id
                """,
                tuple(active_cids),
            ).fetchall()
            for r in inprog_rows:
                rcid = int(r["campaign_id"])
                c_steps = steps_by_camp.get(rcid) or []
                s_idx = int(r["current_step"] or 0)
                slots = _count_followup_slots_due_today(
                    c_steps, s_idx, r["last_sent_at"], now_boot, today_iso
                )
                if slots <= 0:
                    continue
                r_uname = (_clean_handle(r["username"]) or "").lower()
                r_peer_id = (
                    int(r["telegram_user_id"])
                    if r["telegram_user_id"] is not None and not _is_synthetic_peer_id(r["telegram_user_id"])
                    else None
                )
                r_phone = str(r["phone"] or "").strip()
                r_lid = int(r["lead_id"]) if r["lead_id"] is not None else None
                aid_int, _ = _resolve_verified_followup_acc(
                    r["sent_account_id"], r_uname, r_peer_id, r_phone, r_lid
                )
                if aid_int is None or aid_int not in state_by_id:
                    continue
                if _is_same_tg_identity(state_by_id[aid_int]["raw"], r_uname, r_peer_id):
                    continue
                if rcid == int(campaign_id):
                    _add_current_camp_reservation(int(r["id"]), aid_int, slots)
                else:
                    if aid_int not in other_allowed_accs.get(rcid, set()):
                        continue
                    rem_other = other_remaining_cap.get(rcid, 0)
                    if rem_other <= 0:
                        continue
                    capped_slots = min(slots, rem_other)
                    state_by_id[aid_int]["reserved_followups"] += capped_slots
                    other_remaining_cap[rcid] = rem_other - capped_slots

        batch_lead_cols = _table_columns_set(conn, "leads")
        batch_extra_lead_sel = ""
        if "segment" in batch_lead_cols:
            batch_extra_lead_sel += ", l.segment AS lead_segment"
        if "language" in batch_lead_cols:
            batch_extra_lead_sel += ", l.language AS lead_language"
        if "pool_usd" in batch_lead_cols:
            batch_extra_lead_sel += ", l.pool_usd AS lead_pool_usd"
        if "company_domain" in batch_lead_cols:
            batch_extra_lead_sel += ", l.company_domain AS lead_company_domain"
        if "status" in batch_lead_cols:
            batch_extra_lead_sel += ", l.status AS lead_status"
        if "email" in batch_lead_cols:
            batch_extra_lead_sel += ", l.email AS lead_email"
        if "airtable_status" in batch_lead_cols:
            batch_extra_lead_sel += ", l.airtable_status AS lead_airtable_status"
        eligible_rows = conn.execute(
            f"""
            SELECT cr.*, l.niche AS lead_niche, l.created_at AS lead_created_at,
                   l.note AS lead_note, l.description AS lead_description,
                   l.url AS lead_url, l.lead_source AS lead_source{batch_extra_lead_sel}
            FROM campaign_recipients cr
            LEFT JOIN leads l ON l.id = cr.lead_id
            WHERE cr.campaign_id = ?
              AND cr.status IN ('pending', 'in_progress')
              AND cr.current_step < ?
            ORDER BY CASE WHEN COALESCE(cr.current_step, 0) >= 1 THEN 0 ELSE 1 END, cr.id
            """,
            (campaign_id, len(steps)),
        ).fetchall()

        ro_preflight_session = (
            _resolve_and_hydrate_ro_preflight_session(conn, gateway)
            if (
                gateway is not None
                and not is_whatsapp_campaign(camp)
                and any(
                    str((st.get("raw") or {}).get("provider") or "telegram").strip().lower() == "telegram"
                    and not str((st.get("raw") or {}).get("session_path") or "").startswith("data/sessions/demo")
                    for st in connected_states
                )
            )
            else None
        )
        ro_preflight_disabled = False

        async def _tg_send_with_username_fallback(
            active_gw,
            session_path: str,
            peer_target,
            rendered_text: str,
            step_image_url: str | None,
            username: str | None,
        ) -> dict:
            async def _do_send(target_val):
                if step_image_url:
                    try:
                        return await active_gw.send_message(
                            session_path,
                            target_val,
                            rendered_text,
                            None,
                            image_path=step_image_url,
                        )
                    except TypeError:
                        return await active_gw.send_message(
                            session_path, target_val, rendered_text, None
                        )
                return await active_gw.send_message(
                    session_path, target_val, rendered_text, None
                )

            try:
                return await _do_send(peer_target)
            except Exception as send_exc:
                err_blob = str(send_exc or "").casefold()
                clean_uname = str(username or "").strip().lstrip("@")
                if (
                    clean_uname
                    and ("could not find the input entity" in err_blob or "peeruser" in err_blob)
                ):
                    if hasattr(active_gw, "search_dialogs"):
                        try:
                            await active_gw.search_dialogs(session_path, f"@{clean_uname}", limit=1)
                        except Exception:
                            pass
                    return await _do_send(f"@{clean_uname}")
                raise

        is_qa_camp = _is_qa_campaign_name(camp.get("name"))
        is_b2b_camp = _is_b2b_campaign_name(camp.get("name"))
        if is_b2b_camp and not is_qa_camp:
            dedup_scope_cids = [
                int(r["id"])
                for r in conn.execute("SELECT id, name FROM campaigns").fetchall()
                if _is_b2b_campaign_name(r["name"]) and not _is_qa_campaign_name(r["name"])
            ]
        else:
            dedup_scope_cids = [int(campaign_id)]

        recipient_safety_cache: dict[str, dict[str, Any]] = {}
        wa_recipient_safety_cache: dict[str, dict[str, Any]] = {}
        for row in eligible_rows:
            if sent_count >= effective_quota or failed_in_batch >= max_failed_in_batch:
                break
            rec = as_dict(row)
            step_idx = int(rec.get("current_step") or 0)
            if step_idx >= len(steps):
                continue

            step = steps[step_idx]
            now = utc_now()
            stopped_globally, global_stop_reason = _check_recipient_global_stop_or_dnc(conn, rec)
            if stopped_globally:
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET status = 'completed',
                        error_text = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (f"Global stop/DNC: {global_stop_reason}"[:300], now, rec["id"]),
                )
                conn.commit()
                _release_followup_reservation(int(rec["id"]))
                continue
            if respect_delays and step_idx >= 1 and rec.get("last_sent_at"):
                delay_hours = int(step.get("delay_hours") or 0)
                if delay_hours > 0:
                    due_iso = _add_hours_iso(rec["last_sent_at"], delay_hours)
                    if due_iso and due_iso > now:
                        continue

            today_loop_iso = utc_today()
            new_lead_slots_today = (
                1 + _count_followup_slots_due_today(steps, 1, now, now, today_loop_iso)
                if (respect_delays and step_idx == 0)
                else 1
            )
            if respect_delays and step_idx == 0:
                raw_camp_reserve = sum(
                    min(
                        camp_reserved_by_acc.get(st["id"], 0),
                        _followup_reserve_cap(st["daily_limit"]),
                        max(0, st["daily_limit"] - st["sent_today"]),
                    )
                    for st in connected_states
                    if not st.get("disabled") and not st.get("dead")
                )
                camp_followup_reserve = min(
                    raw_camp_reserve,
                    _followup_reserve_cap(campaign_daily_limit),
                )
                if campaign_remaining - sent_count - camp_followup_reserve < new_lead_slots_today:
                    break

            clean_rec_uname = (_clean_handle(rec.get("username")) or "").lower()
            clean_rec_phone = str(rec.get("phone") or "").strip()
            raw_rec_tg_id = rec.get("telegram_user_id")
            real_rec_peer_id = (
                int(raw_rec_tg_id)
                if raw_rec_tg_id is not None and not _is_synthetic_peer_id(raw_rec_tg_id)
                else None
            )
            rec_peer_str = str(real_rec_peer_id) if real_rec_peer_id is not None else ""
            rec_lead_id = int(rec["lead_id"]) if rec.get("lead_id") is not None else None

            camp_provider_hint = "whatsapp" if is_whatsapp_campaign(camp) else "telegram"
            step_ctx = _attach_campaign_meta_to_step(step, camp, provider=camp_provider_hint)
            rendered_text = _render_step_text(
                step_ctx, step_idx, rec, campaign_name=camp.get("name")
            )
            step_image_url = resolve_step_image_url(
                step_ctx, step_idx, camp=camp, provider=camp_provider_hint
            )
            initial_variant_key_pre = str(rec.get("variant_key") or "").strip() or None
            if (
                initial_variant_key_pre
                and initial_variant_key_pre.upper() == "B"
                and step_idx in (0, 1, 2)
                and _should_render_egobreak_variant_b(camp, step, rec, step_idx=step_idx)
            ):
                pre_b_steps = _build_variant_b_steps(rec, provider=camp_provider_hint)
                if pre_b_steps is not None and pre_b_steps[step_idx]:
                    rendered_text = pre_b_steps[step_idx]
                    if step_idx == 2:
                        step_image_url = None

            if (
                _has_legacy_creatoros_brand(camp.get("name"))
                or _has_legacy_creatoros_brand(camp.get("custom_step_templates_json"))
                or _has_legacy_creatoros_brand(rendered_text)
            ):
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET status = 'failed',
                        error_text = 'Заблокировано: обнаружен устаревший бренд CreatorOS',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, rec["id"]),
                )
                conn.commit()
                _release_followup_reservation(int(rec["id"]))
                continue

            if int(step.get("step_order") or (step_idx + 1)) != step_idx + 1 or (
                step_idx == 0
                and (
                    _is_followup_step1_violation(rendered_text)
                    or _is_followup_step1_violation(step.get("template_text"))
                )
            ):
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET status = 'failed',
                        error_text = 'Заблокировано: follow-up запрещён до Step 1',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, rec["id"]),
                )
                conn.commit()
                _release_followup_reservation(int(rec["id"]))
                continue

            camp_prof_send = str(camp.get("copy_profile") or "").strip().lower()
            if (
                camp_prof_send in ("softugc_v3", "softugc_v3_ru")
                and not _is_qa_campaign_name(camp.get("name"))
                and rendered_text.strip()
            ):
                from leadgen.softugc_v3_copy import has_v3_legacy_or_tag_violation

                v3_bad_send, v3_bad_reason = has_v3_legacy_or_tag_violation(
                    rendered_text, step_order=step_idx + 1, lead_name=str(rec.get("name") or "")
                )
                if v3_bad_send:
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'failed',
                            error_text = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (f"Заблокировано v3-гейтом: {v3_bad_reason}"[:300], now, rec["id"]),
                    )
                    conn.commit()
                    _release_followup_reservation(int(rec["id"]))
                    continue

            camp_lang = str(camp.get("language") or "").strip().lower()
            if camp_lang in ("ru", "en", "ar") and (rendered_text.strip() or not step_image_url):
                lang_ok, lang_reason = _validate_recipient_copy_language(rendered_text, camp_lang, rec)
                if not lang_ok:
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'failed',
                            error_text = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            f"Заблокировано: несоответствие языка кампании ({camp_lang}): {lang_reason}",
                            now,
                            rec["id"],
                        ),
                    )
                    conn.commit()
                    _release_followup_reservation(int(rec["id"]))
                    continue

            if not is_qa_camp:
                from app.hygiene import _has_messenger_contact, sniper_lead_violation_reason

                if not _has_messenger_contact(
                    username=clean_rec_uname,
                    phone=clean_rec_phone,
                    telegram_user_id=real_rec_peer_id,
                ):
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'completed',
                            error_text = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (ICP_GUARD_ERROR, now, rec["id"]),
                    )
                    conn.commit()
                    _release_followup_reservation(int(rec["id"]))
                    continue

                is_ofm_rec_camp = is_ofm_campaign(camp)
                eff_rec_segment = str(
                    camp.get("segment") or rec.get("lead_segment") or rec.get("segment") or ""
                ).strip().lower()
                sniper_reason = sniper_lead_violation_reason(
                    name=str(rec.get("name") or ""),
                    company=str(rec.get("company") or ""),
                    niche=str(rec.get("category") or rec.get("lead_niche") or ""),
                    note=f"{rec.get('their_angle') or ''}\n{rec.get('note') or ''}\n{rec.get('lead_note') or ''}".strip(),
                    description=str(rec.get("lead_description") or ""),
                    url=str(rec.get("website") or rec.get("lead_url") or ""),
                    lead_source=str(rec.get("lead_source") or ""),
                    vacancies_enabled=is_vacancy_campaign(camp),
                    ofm_enabled=is_ofm_rec_camp,
                    segment=eff_rec_segment,
                )
                if not sniper_reason:
                    sniper_reason = _whale_icp_guard_reason(rec, camp)
                if sniper_reason:
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'completed',
                            error_text = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (ICP_GUARD_ERROR, now, rec["id"]),
                    )
                    conn.commit()
                    _release_followup_reservation(int(rec["id"]))
                    continue

            if step_idx == 0:
                if _is_stale_vacancy_step1(
                    rec,
                    step_idx=step_idx,
                    camp=camp,
                    campaign_name=camp.get("name"),
                    now_dt=eff_now_dt,
                ):
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'completed',
                            error_text = 'Пропущен: устаревшая вакансия (>72ч)',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, rec["id"]),
                    )
                    conn.commit()
                    continue
                if _is_recipient_source_quarantined(conn, rec):
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'completed',
                            error_text = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (QUARANTINED_SOURCE_ERROR, now, rec["id"]),
                    )
                    conn.commit()
                    continue
                if is_legacy_exhausted_recipient(
                    rec, step_idx=0, campaign_name=camp.get("name")
                ):
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'completed',
                            error_text = 'Пропущен: лид из старой отработанной базы 1300+',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, rec["id"]),
                    )
                    conn.commit()
                    continue
                # Guard 3a: Anti-duplicate across campaign_recipients (username, real telegram_user_id, lead_id, or normalized phone)
                rec_extra = _extract_extra_fields(rec)
                _allow_reengage_flag = (
                    str(rec_extra.get("allow_reengage_unread") or "").strip().lower()
                    in ("1", "true", "yes")
                )
                allow_reengage_cid = (
                    (safe_int(rec_extra.get("allow_reengage_from_campaign_id"), 0) or 0)
                    if _allow_reengage_flag
                    else 0
                )
                reengage_unlocked_at = str(rec_extra.get("reengage_unlocked_at") or "").strip()
                has_already_contacted_dup = False
                norm_rec_phone_digits = re.sub(r"\D+", "", clean_rec_phone)
                if dedup_scope_cids and (
                    clean_rec_uname
                    or norm_rec_phone_digits
                    or real_rec_peer_id is not None
                    or rec_lead_id is not None
                ):
                    ph_scope = ",".join("?" for _ in dedup_scope_cids)
                    cand_rows = conn.execute(
                        f"""
                        SELECT id, campaign_id, status, username, phone, telegram_user_id, lead_id
                        FROM campaign_recipients
                        WHERE id != ?
                          AND campaign_id IN ({ph_scope})
                          AND (
                              COALESCE(current_step, 0) >= 1
                              OR status IN ('in_progress', 'completed', 'replied')
                          )
                        """,
                        (
                            int(rec["id"]),
                            *dedup_scope_cids,
                        ),
                    ).fetchall()
                    for crow in cand_rows:
                        other_u = (_clean_handle(crow["username"]) or "").lower()
                        other_p_digits = re.sub(r"\D+", "", str(crow["phone"] or ""))
                        other_tid = crow["telegram_user_id"]
                        other_real_tid = (
                            int(other_tid)
                            if other_tid is not None and not _is_synthetic_peer_id(other_tid)
                            else None
                        )
                        other_lid = int(crow["lead_id"]) if crow["lead_id"] is not None else None
                        if (
                            (clean_rec_uname and other_u == clean_rec_uname)
                            or (len(norm_rec_phone_digits) >= 7 and other_p_digits == norm_rec_phone_digits)
                            or (real_rec_peer_id is not None and other_real_tid == real_rec_peer_id)
                            or (rec_lead_id is not None and other_lid == rec_lead_id)
                        ):
                            if (
                                allow_reengage_cid > 0
                                and int(crow["campaign_id"] or 0) == allow_reengage_cid
                                and str(crow["status"] or "").strip().lower() != "replied"
                            ):
                                continue
                            has_already_contacted_dup = True
                            break
                if has_already_contacted_dup:
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'completed',
                            error_text = 'Пропущен дубль: контакт уже получал аутрич',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, rec["id"]),
                    )
                    conn.commit()
                    continue

                # Guard 3b: Anti-duplicate outgoing outreach message already in messages
                stripped_rendered = rendered_text.strip()
                if stripped_rendered and (clean_rec_uname or rec_peer_str or norm_rec_phone_digits):
                    cand_msgs = conn.execute(
                        """
                        SELECT d.account_id, d.phone, m.sent_at, m.text
                        FROM dialogs d
                        JOIN messages m ON m.dialog_id = d.id
                        WHERE m.direction = 'out'
                          AND m.deleted_at IS NULL
                          AND (
                              (? != '' AND lower(trim(coalesce(d.username, ''), '@')) = lower(?))
                              OR (? != '' AND d.peer_id = ?)
                              OR (? != '' AND replace(replace(replace(coalesce(d.phone, ''), '+', ''), ' ', ''), '-', '') = ?)
                          )
                        ORDER BY m.sent_at DESC, m.id DESC
                        """,
                        (
                            clean_rec_uname,
                            clean_rec_uname,
                            rec_peer_str,
                            real_rec_peer_id,
                            norm_rec_phone_digits,
                            norm_rec_phone_digits,
                        ),
                    ).fetchall()
                    camp_low = str(camp.get("name") or "").lower()
                    is_vac_camp = "ваканс" in camp_low or "vacanc" in camp_low

                    def _is_guard3b_dup_msg(msg_row) -> bool:
                        txt = str(msg_row["text"] or "").strip()
                        if txt == stripped_rendered:
                            return True
                        if is_vac_camp:
                            return False
                        if not any(
                            marker in txt.lower()
                            for marker in ("softugc", "183.5m", "creatoros", "revshare or cpa")
                        ):
                            return False
                        m_sent_at = str(msg_row["sent_at"] or "").strip()
                        if (
                            allow_reengage_cid > 0
                            and reengage_unlocked_at
                            and m_sent_at
                            and m_sent_at < reengage_unlocked_at
                        ):
                            return False
                        return True

                    dup_msg = next((m for m in cand_msgs if _is_guard3b_dup_msg(m)), None)
                    if dup_msg is not None:
                        dup_acc = (
                            int(dup_msg["account_id"])
                            if dup_msg["account_id"] is not None
                            else rec.get("assigned_account_id")
                        )
                        dup_sent_at = str(dup_msg["sent_at"] or now)
                        synced_step = max(int(rec.get("current_step") or 0), 1)
                        synced_status = "completed" if synced_step >= len(steps) else "in_progress"
                        conn.execute(
                            """
                            UPDATE campaign_recipients
                            SET current_step = ?,
                                status = ?,
                                sent_account_id = COALESCE(sent_account_id, ?),
                                assigned_account_id = COALESCE(assigned_account_id, ?),
                                last_sent_at = COALESCE(last_sent_at, ?),
                                error_text = NULL,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                synced_step,
                                synced_status,
                                dup_acc,
                                dup_acc,
                                dup_sent_at,
                                now,
                                rec["id"],
                            ),
                        )
                        conn.commit()
                        if respect_delays and synced_status == "in_progress" and dup_acc is not None:
                            dup_slots = _count_followup_slots_due_today(
                                steps, synced_step, dup_sent_at, now, today_loop_iso
                            )
                            _add_current_camp_reservation(int(rec["id"]), int(dup_acc), dup_slots)
                        continue

            pinned_followup_acc_id: int | None = None
            if step_idx >= 1:
                # Guard 2a & 2b: Resolve sent_account_id strictly and require real prior outgoing message in messages
                resolved_hist_acc, needs_hist_repair = _resolve_verified_followup_acc(
                    rec.get("sent_account_id"),
                    clean_rec_uname,
                    real_rec_peer_id,
                    clean_rec_phone,
                    rec_lead_id,
                )
                if resolved_hist_acc is not None:
                    pinned_followup_acc_id = resolved_hist_acc
                    if needs_hist_repair:
                        rec["sent_account_id"] = resolved_hist_acc
                        conn.execute(
                            """
                            UPDATE campaign_recipients
                            SET sent_account_id = ?,
                                assigned_account_id = COALESCE(assigned_account_id, ?),
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (resolved_hist_acc, resolved_hist_acc, now, rec["id"]),
                        )
                        conn.commit()
                if pinned_followup_acc_id is None:
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'completed',
                            error_text = 'Фоллоу-ап заблокирован: нет предыдущего сообщения в чате',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, rec["id"]),
                    )
                    conn.commit()
                    _release_followup_reservation(int(rec["id"]))
                    continue
                if _check_followup_already_sent_or_not_due(
                    rec,
                    step_idx,
                    rendered_text,
                    clean_rec_uname,
                    real_rec_peer_id,
                    clean_rec_phone,
                    rec_lead_id,
                    now,
                    today_loop_iso,
                ):
                    continue

            if not is_qa_camp and has_last_mile_icp_defect(
                rec,
                step_idx=step_idx,
                rendered_text=rendered_text,
                step=step,
                steps=steps,
                is_qa_camp=is_qa_camp,
                campaign_name=camp.get("name"),
                camp=camp,
            ):
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET status = 'completed',
                        error_text = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (ICP_GUARD_ERROR, now, rec["id"]),
                )
                conn.commit()
                _release_followup_reservation(int(rec["id"]))
                continue

            if camp_provider_hint == "telegram":
                priv_ok, priv_reason = _guard_is_private_human_tg_target(
                    _extract_recipient_tg_target_meta(rec)
                )
                if not priv_ok:
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'completed',
                            error_text = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            f"{TG_NON_PRIVATE_BLOCKED_ERROR}: {priv_reason}"[:300],
                            now,
                            rec["id"],
                        ),
                    )
                    conn.commit()
                    _release_followup_reservation(int(rec["id"]))
                    continue

            sent_this_recipient = False
            no_accounts_left = False
            no_new_lead_quota_left = False
            jitter_applied = False
            replied_skipped = False
            rotated_after_failure = False
            recipient_excluded_accounts: set[int] = set()
            phone_direct_capped_accounts: set[int] = set()
            phone_direct_disallowed_accounts: set[int] = set()
            spambot_retried_accounts: set[int] = set()
            premium_required_for_rec = False
            contact_req_cache: dict[str, dict[str, Any]] = {}
            initial_variant_key: str | None = str(rec.get("variant_key") or "").strip() or None
            assigned_variant_key: str | None = initial_variant_key
            variant_b_steps_to_persist: tuple[str, str, str] | None = None
            rec_e164 = _normalize_phone_e164(clean_rec_phone)
            effective_rendered_text = rendered_text
            effective_step_image_url = step_image_url
            while True:
                any_quota_left = any(
                    not st.get("disabled")
                    and st["sent_today"] < min(st["daily_limit"], st["paced_limit"])
                    for st in connected_states
                )
                if not any_quota_left:
                    no_accounts_left = True
                    break
                globally_available = [
                    st
                    for st in connected_states
                    if not st.get("disabled")
                    and st["sent_today"] < st["paced_limit"]
                    and (
                        st["daily_limit"]
                        - st["sent_today"]
                        - (
                            min(st["reserved_followups"], _followup_reserve_cap(st["daily_limit"]))
                            if (respect_delays and step_idx == 0)
                            else 0
                        )
                        >= (new_lead_slots_today if step_idx == 0 else 1)
                    )
                    and not st.get("spambot_warm_only")
                    and (step_idx >= 1 or not st.get("cis_geo_blocked"))
                    and (step_idx >= 1 or not st.get("wa_cold_blocked"))
                    and not st.get("tg_cold_blocked")
                ]
                if not globally_available:
                    if step_idx == 0:
                        no_new_lead_quota_left = True
                    break
                excluded_for_rec = (
                    recipient_excluded_accounts
                    | phone_direct_capped_accounts
                    | phone_direct_disallowed_accounts
                )
                available = [
                    st
                    for st in globally_available
                    if st["id"] not in excluded_for_rec
                    and not _is_same_tg_identity(st["raw"], clean_rec_uname, real_rec_peer_id)
                ]
                if premium_required_for_rec and available:
                    prem_candidates = [
                        st for st in available if _is_account_tg_premium(conn, st["raw"])
                    ]
                    if prem_candidates:
                        available = prem_candidates
                    else:
                        available = []
                if not available:
                    capped_only_candidates = [
                        st
                        for st in globally_available
                        if st["id"] in phone_direct_capped_accounts
                        and st["id"] not in recipient_excluded_accounts
                        and st["id"] not in phone_direct_disallowed_accounts
                        and not _is_same_tg_identity(st["raw"], clean_rec_uname, real_rec_peer_id)
                    ]
                    if step_idx == 0 and premium_required_for_rec:
                        conn.execute(
                            """
                            UPDATE campaign_recipients
                            SET status = 'failed',
                                error_text = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (TG_PREMIUM_REQUIRED_ERROR, now, rec["id"]),
                        )
                        _enqueue_paid_stars_multichannel_fallback(
                            conn, rec, stars_amount=0, now_iso=now
                        )
                        conn.commit()
                        _release_followup_reservation(int(rec["id"]))
                        failed_in_batch += 1
                    elif (
                        step_idx == 0
                        and phone_direct_disallowed_accounts
                        and not capped_only_candidates
                    ):
                        conn.execute(
                            """
                            UPDATE campaign_recipients
                            SET status = 'failed',
                                error_text = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                f"Заблокировано: {TG_PHONE_DIRECT_BLOCKED_ERROR}",
                                now,
                                rec["id"],
                            ),
                        )
                        rec_lead_id = safe_int(rec.get("lead_id"))
                        raw_phone_fb = str(rec.get("phone") or "").strip()
                        if not raw_phone_fb and rec_lead_id is not None:
                            try:
                                ph_row = conn.execute(
                                    "SELECT phone FROM leads WHERE id = ?",
                                    (rec_lead_id,),
                                ).fetchone()
                                if ph_row is not None and ph_row[0]:
                                    raw_phone_fb = str(ph_row[0]).strip()
                            except sqlite3.Error as ph_err:
                                logger.debug("Failed loading fallback phone for lead_id=%s: %s", rec_lead_id, ph_err)
                        phone_digits = re.sub(r"\D+", "", raw_phone_fb)
                        if len(phone_digits) >= 7 and rec_lead_id is not None:
                            wa_direct_url = f"https://wa.me/{phone_digits}"
                            try:
                                conn.execute(
                                    """
                                    UPDATE leads
                                    SET manual_action_url = ?,
                                        updated_at = ?
                                    WHERE id = ?
                                      AND COALESCE(trim(manual_action_url), '') = ''
                                    """,
                                    (wa_direct_url, now, rec_lead_id),
                                )
                            except sqlite3.Error as wa_err:
                                logger.debug("Failed updating wa.me manual_action_url for lead_id=%s: %s", rec_lead_id, wa_err)
                        _enqueue_paid_stars_multichannel_fallback(
                            conn, rec, stars_amount=0, now_iso=now
                        )
                        conn.commit()
                        _release_followup_reservation(int(rec["id"]))
                    elif step_idx == 0 and recipient_excluded_accounts and not capped_only_candidates:
                        conn.execute(
                            """
                            UPDATE campaign_recipients
                            SET status = 'failed',
                                error_text = 'Telegram отклонил холодный контакт со всех аккаунтов (региональное ограничение)',
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (now, rec["id"]),
                        )
                        conn.commit()
                        failed_in_batch += 1
                    break

                assigned_id = rec.get("assigned_account_id")
                if step_idx >= 1:
                    # Guard 2c: Strictly use sent_account_id ONLY — NEVER rotate follow-up to another account
                    if pinned_followup_acc_id is None or int(pinned_followup_acc_id) not in state_by_id:
                        chosen_state = None
                    else:
                        pinned_state = state_by_id[int(pinned_followup_acc_id)]
                        if _is_same_tg_identity(
                            pinned_state["raw"], clean_rec_uname, real_rec_peer_id
                        ):
                            _release_followup_reservation(int(rec["id"]))
                            chosen_state = None
                        elif (
                            not pinned_state.get("disabled")
                            and not pinned_state.get("dead")
                            and not pinned_state.get("tg_cold_blocked")
                            and pinned_state["id"] not in excluded_for_rec
                            and pinned_state["sent_today"] < min(pinned_state["daily_limit"], pinned_state["paced_limit"])
                        ):
                            chosen_state = pinned_state
                        else:
                            chosen_state = None
                elif assigned_id is not None and int(assigned_id) in state_by_id:
                    pinned_state = state_by_id[int(assigned_id)]
                    if (
                        not pinned_state.get("disabled")
                        and not pinned_state.get("spambot_warm_only")
                        and not pinned_state.get("cis_geo_blocked")
                        and not pinned_state.get("wa_cold_blocked")
                        and not pinned_state.get("tg_cold_blocked")
                        and (
                            not premium_required_for_rec
                            or _is_account_tg_premium(conn, pinned_state["raw"])
                        )
                        and pinned_state["id"] not in excluded_for_rec
                        and pinned_state["sent_today"] < pinned_state["paced_limit"]
                        and (
                            pinned_state["daily_limit"]
                            - pinned_state["sent_today"]
                            - (
                                min(
                                    pinned_state["reserved_followups"],
                                    _followup_reserve_cap(pinned_state["daily_limit"]),
                                )
                                if respect_delays
                                else 0
                            )
                            >= new_lead_slots_today
                        )
                        and not _is_same_tg_identity(
                            pinned_state["raw"], clean_rec_uname, real_rec_peer_id
                        )
                    ):
                        chosen_state = pinned_state
                    else:
                        chosen_state = min(
                            available,
                            key=_least_loaded_account_key,
                        )
                else:
                    chosen_state = min(
                        available,
                        key=_least_loaded_account_key,
                    )

                if chosen_state is None:
                    break

                chosen_account_id = chosen_state["id"]
                try:
                    live_acc = load_account(conn, chosen_account_id)
                except LookupError:
                    chosen_state["disabled"] = True
                    continue
                chosen_state["raw"] = live_acc
                eligible_now, _elig_reason = is_account_eligible_for_outreach(
                    live_acc, allow_spambot_warm=False
                )
                if not eligible_now:
                    if is_account_eligible_for_outreach(live_acc, allow_spambot_warm=True)[0]:
                        chosen_state["spambot_warm_only"] = True
                    chosen_state["disabled"] = True
                    continue
                if (
                    step_idx == 0
                    and str(live_acc.get("provider") or "telegram").strip().lower() == "telegram"
                    and _is_cis_geo_restricted_campaign(conn, camp)
                    and not _guard_is_account_geo_allowed_for_campaign(
                        live_acc,
                        camp if camp.get("block_cis_sim_for_en") else {**camp, "block_cis_sim_for_en": True},
                    )[0]
                ):
                    chosen_state["cis_geo_blocked"] = True
                    continue
                live_daily_lim = _coerce_outreach_daily_limit(
                    live_acc.get("daily_limit"),
                    _coerce_outreach_daily_limit(chosen_state.get("daily_limit"), 20),
                )
                live_global_sent = get_account_global_sent_today(
                    conn, chosen_account_id, acc_raw=live_acc, today=today_loop_iso
                )
                chosen_state["daily_limit"] = live_daily_lim
                chosen_state["sent_today"] = max(int(chosen_state["sent_today"]), live_global_sent)
                if chosen_state["sent_today"] >= live_daily_lim:
                    continue

                account_raw = live_acc
                acc_provider = (account_raw.get("provider") or "telegram").strip().lower()
                assigned_variant_key = initial_variant_key
                variant_b_steps_to_persist = None
                effective_rendered_text = rendered_text
                effective_step_image_url = None if acc_provider == "whatsapp" else step_image_url
                if (
                    step_idx in (1, 2)
                    and (assigned_variant_key or "").upper() == "B"
                    and _should_render_egobreak_variant_b(camp, step, rec, step_idx=step_idx)
                ):
                    b_followup_steps = _build_variant_b_steps(rec, provider=acc_provider)
                    if b_followup_steps is not None and b_followup_steps[step_idx]:
                        effective_rendered_text = b_followup_steps[step_idx]
                        variant_b_steps_to_persist = b_followup_steps
                        if step_idx == 2:
                            effective_step_image_url = None
                if acc_provider == "whatsapp" and (step_idx == 2 or int(step.get("step_order") or 0) == 3):
                    effective_step_image_url = None
                    if "doing me dirty" in effective_rendered_text.lower():
                        wa_brand_hint = str(rec.get("company") or rec.get("name") or "your brand").strip()
                        try:
                            from leadgen.outreach_copy import render_whale_whatsapp_step3

                            effective_rendered_text = render_whale_whatsapp_step3(wa_brand_hint)
                        except ImportError:
                            effective_rendered_text = (
                                "Hey, bumping this once in case it got buried. "
                                f"Happy to send 3 quick demo reels for {wa_brand_hint} whenever you want to take a look."
                            )
                if not effective_rendered_text.strip() and not effective_step_image_url:
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = 'failed',
                            error_text = 'Заблокировано: пустое сообщение после удаления вложения',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, rec["id"]),
                    )
                    conn.commit()
                    _release_followup_reservation(int(rec["id"]))
                    break
                session_path = str(account_raw.get("session_path") or "")
                is_demo_session = session_path.startswith("data/sessions/demo")
                active_gw = wa_gateway if acc_provider == "whatsapp" else gateway
                if not is_demo_session and active_gw is None:
                    chosen_state["disabled"] = True
                    continue
                if acc_provider == "whatsapp" and not is_demo_session and step_idx == 0:
                    from app.whatsapp_gateway import evaluate_wa_cold_send_guard

                    wa_rec_phone = str(rec.get("phone") or "")
                    wa_allowed, wa_reason = evaluate_wa_cold_send_guard(
                        conn,
                        account_raw,
                        wa_rec_phone,
                        effective_rendered_text,
                        now_dt=eff_now_dt,
                    )
                    if not wa_allowed:
                        if wa_reason.startswith(
                            ("warmup_day_", "warmup_daily_cap_reached", "reply_ratio_breaker")
                        ):
                            chosen_state["wa_cold_blocked"] = True
                            continue
                        break
                if (
                    acc_provider == "whatsapp"
                    and not is_demo_session
                    and step_idx == 0
                    and os.environ.get("CRMTG_FORCE_NO_JITTER") != "1"
                ):
                    WA_MIN_COLD_INTERVAL_SECONDS = 480

                    last_cold_dt = chosen_state.get("wa_last_cold_dt")
                    if last_cold_dt is not None:
                        elapsed_s = (eff_now_dt - last_cold_dt).total_seconds()
                        if elapsed_s < WA_MIN_COLD_INTERVAL_SECONDS:
                            chosen_state["wa_cold_blocked"] = True
                            continue
                use_gateway = active_gw is not None and not is_demo_session
                use_phone_direct_primary = (
                    acc_provider == "telegram"
                    and not clean_rec_uname
                    and bool(rec_e164)
                    and use_gateway
                    and hasattr(active_gw, "send_message_by_phone")
                )
                if use_phone_direct_primary:
                    pd_allowed, _pd_reason = _guard_is_phone_direct_allowed_on_account(account_raw)
                    if not pd_allowed:
                        phone_direct_disallowed_accounts.add(chosen_account_id)
                        if step_idx >= 1:
                            _release_followup_reservation(int(rec["id"]))
                            break
                        continue
                if use_phone_direct_primary and step_idx == 0:
                    pd_sent_today = get_tg_phone_direct_sent_today(
                        conn, chosen_account_id, today=today_loop_iso
                    )
                    if pd_sent_today >= MAX_TG_PHONE_DIRECT_PER_ACCOUNT_DAY:
                        phone_direct_capped_accounts.add(chosen_account_id)
                        continue

                if not jitter_applied and jitter_range is not None and len(jitter_range) == 2:
                    jitter_applied = True
                    if os.environ.get("CRMTG_FORCE_NO_JITTER") == "1":
                        jitter_delays_ms.append(0)
                    else:
                        j_min = max(0.0, float(jitter_range[0]))
                        j_max = max(j_min, float(jitter_range[1]))
                        j_sec = random.uniform(j_min, j_max)
                        jitter_delays_ms.append(int(round(j_sec * 1000)))
                        if j_sec > 0:
                            await asyncio.sleep(j_sec)

                replied_skipped = False
                dialog = None
                slot_reserved = False
                session_lease_acquired = False
                session_lease_owner = f"outreach:{os.getpid()}:{int(campaign_id)}"
                if acc_provider == "telegram" and use_gateway:
                    lease_ok, lease_reason = acquire_single_session_lease(
                        conn,
                        chosen_account_id,
                        owner_id=session_lease_owner,
                        proxy_url=account_raw.get("proxy_url"),
                    )
                    if not lease_ok:
                        logger.warning(
                            "Single-session lease conflict for account %s: %s",
                            chosen_account_id,
                            lease_reason,
                        )
                        chosen_state["disabled"] = True
                        continue
                    session_lease_acquired = True
                try:
                    if acc_provider == "whatsapp":
                        dialog = _ensure_recipient_dialog(
                            conn, chosen_account_id, rec, now, provider="whatsapp"
                        )
                        conn.commit()
                    else:
                        need_username_resolve = (
                            not rec.get("telegram_user_id")
                            or _is_synthetic_peer_id(rec["telegram_user_id"])
                            or rotated_after_failure
                            or (
                                rec.get("assigned_account_id") is not None
                                and int(rec["assigned_account_id"]) != chosen_account_id
                            )
                        )
                        if (
                            use_gateway
                            and rec.get("username")
                            and need_username_resolve
                            and hasattr(active_gw, "search_dialogs")
                        ):
                            found = None
                            if step_idx == 0 and ro_preflight_session and not ro_preflight_disabled:
                                try:
                                    found = await active_gw.search_dialogs(
                                        ro_preflight_session, f"@{rec['username']}", limit=1
                                    )
                                except Exception as ro_sd_exc:
                                    ro_preflight_disabled = True
                                    logger.warning(
                                        "RO preflight search_dialogs failed for @%s (%s); falling back to sender session",
                                        rec.get("username"),
                                        ro_sd_exc,
                                    )
                                    found = None
                            if found is None and (step_idx >= 1 or not ro_preflight_session or ro_preflight_disabled):
                                found = await active_gw.search_dialogs(session_path, f"@{rec['username']}", limit=1)
                            if found and isinstance(found[0], Mapping):
                                found_priv_ok, found_priv_reason = _guard_is_private_human_tg_target(
                                    found[0]
                                )
                                if not found_priv_ok:
                                    conn.execute(
                                        """
                                        UPDATE campaign_recipients
                                        SET status = 'completed',
                                            error_text = ?,
                                            updated_at = ?
                                        WHERE id = ?
                                        """,
                                        (
                                            f"{TG_NON_PRIVATE_BLOCKED_ERROR}: {found_priv_reason}"[:300],
                                            now,
                                            rec["id"],
                                        ),
                                    )
                                    conn.commit()
                                    replied_skipped = True
                                    break
                            if found and found[0].get("telegram_user_id"):
                                real_tg_id = int(found[0]["telegram_user_id"])
                                rec["telegram_user_id"] = real_tg_id
                                conn.execute(
                                    "UPDATE campaign_recipients SET telegram_user_id = ? WHERE id = ?",
                                    (real_tg_id, rec["id"]),
                                )
                                if rec.get("lead_id"):
                                    try:
                                        conn.execute(
                                            "UPDATE leads SET telegram_user_id = ?, updated_at = ? WHERE id = ?",
                                            (real_tg_id, now, rec["lead_id"]),
                                        )
                                    except sqlite3.IntegrityError:
                                        logger.debug("Duplicate telegram_user_id=%s on lead_id=%s", real_tg_id, rec["lead_id"])

                        dialog = _ensure_recipient_dialog(
                            conn, chosen_account_id, rec, now, provider="telegram"
                        )
                        conn.commit()
                        if isinstance(dialog, Mapping) and str(dialog.get("peer_type") or "user").strip().lower() != "user":
                            _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                            conn.execute(
                                """
                                UPDATE campaign_recipients
                                SET status = 'completed',
                                    error_text = ?,
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    f"{TG_NON_PRIVATE_BLOCKED_ERROR}: dialog_peer_type:{dialog.get('peer_type')}"[:300],
                                    now,
                                    rec["id"],
                                ),
                            )
                            conn.commit()
                            replied_skipped = True
                            break

                    tg_preflight_target: str | None = None
                    if acc_provider == "telegram":
                        if clean_rec_uname:
                            tg_preflight_target = f"@{clean_rec_uname}"
                        elif real_rec_peer_id is not None and not _is_synthetic_peer_id(real_rec_peer_id):
                            tg_preflight_target = str(real_rec_peer_id)
                        elif (
                            isinstance(dialog, Mapping)
                            and dialog.get("peer_id") is not None
                            and not _is_synthetic_peer_id(dialog["peer_id"])
                        ):
                            tg_preflight_target = str(dialog["peer_id"])

                    # Pre-flight Telegram contact requirements check ($0 Paid Stars policy + Premium routing)
                    if (
                        acc_provider == "telegram"
                        and step_idx == 0
                        and use_gateway
                        and tg_preflight_target is not None
                        and hasattr(active_gw, "get_requirements_to_contact")
                    ):
                        req_target = tg_preflight_target
                        req_info = contact_req_cache.get(req_target)
                        if req_info is None:
                            using_ro_req = bool(ro_preflight_session and not ro_preflight_disabled)
                            req_sess = ro_preflight_session if using_ro_req else session_path
                            try:
                                req_map = await active_gw.get_requirements_to_contact(
                                    req_sess, [req_target]
                                )
                            except Exception as req_exc:
                                if using_ro_req:
                                    ro_preflight_disabled = True
                                    logger.warning(
                                        "RO preflight get_requirements_to_contact failed for %s (%s); disabling RO for batch",
                                        req_target,
                                        req_exc,
                                    )
                                else:
                                    logger.debug(
                                        "get_requirements_to_contact skipped for %s: %s",
                                        req_target,
                                        req_exc,
                                    )
                                req_map = {}
                            if isinstance(req_map, Mapping):
                                req_info = (
                                    req_map.get(req_target)
                                    or req_map.get(req_target.lstrip("@"))
                                    or (req_map.get(clean_rec_uname) if clean_rec_uname else None)
                                    or (req_map.get(f"@{clean_rec_uname}") if clean_rec_uname else None)
                                )
                                if req_info is None:
                                    tgt_low = req_target.lstrip("@").lower()
                                    for rk, rv in req_map.items():
                                        if str(rk).lstrip("@").lower() == tgt_low and isinstance(rv, Mapping):
                                            req_info = rv
                                            break
                                if req_info is None and len(req_map) == 1:
                                    sole_val = next(iter(req_map.values()))
                                    if isinstance(sole_val, Mapping):
                                        req_info = sole_val
                            req_info = dict(req_info) if isinstance(req_info, Mapping) else {"kind": "unknown", "stars_amount": 0}
                            contact_req_cache[req_target] = req_info

                        req_decision = _guard_evaluate_contact_requirement(req_info)
                        req_action = str(req_decision.get("action") or "send").strip().lower()
                        if req_action == "reroute_multichannel":
                            _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                            conn.execute(
                                """
                                UPDATE campaign_recipients
                                SET status = 'failed',
                                    error_text = ?,
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (TG_PAID_STARS_REROUTED_ERROR, now, rec["id"]),
                            )
                            _enqueue_paid_stars_multichannel_fallback(
                                conn,
                                rec,
                                stars_amount=int(req_decision.get("stars_amount") or 0),
                                now_iso=now,
                            )
                            conn.commit()
                            replied_skipped = True
                            break
                        if req_action == "require_premium" and not _is_account_tg_premium(conn, account_raw):
                            _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                            conn.commit()
                            recipient_excluded_accounts.add(chosen_account_id)
                            premium_required_for_rec = True
                            rotated_after_failure = True
                            continue

                    # Pre-flight Telegram activity & anti-ban safety gate on Step 1 (step_idx == 0 ONLY!)
                    if (
                        acc_provider == "telegram"
                        and step_idx == 0
                        and use_gateway
                        and tg_preflight_target is not None
                        and hasattr(active_gw, "inspect_recipient_safety")
                    ):
                        req_target = tg_preflight_target
                        safety_info = recipient_safety_cache.get(req_target)
                        if safety_info is None:
                            try:
                                max_inactive_days = max(
                                    1, int(os.environ.get("TG_MAX_INACTIVE_DAYS", "30") or "30")
                                )
                            except (TypeError, ValueError):
                                max_inactive_days = 30
                            raw_safety = None
                            using_ro_safety = bool(ro_preflight_session and not ro_preflight_disabled)
                            safety_sess = ro_preflight_session if using_ro_safety else session_path
                            try:
                                inspect_fn = getattr(active_gw, "inspect_recipient_safety")
                                accepts_max_days = False
                                try:
                                    sig_insp = inspect.signature(inspect_fn)
                                    accepts_max_days = "max_inactive_days" in sig_insp.parameters or any(
                                        p.kind == inspect.Parameter.VAR_KEYWORD
                                        for p in sig_insp.parameters.values()
                                    )
                                except (TypeError, ValueError):
                                    accepts_max_days = False
                                if accepts_max_days:
                                    raw_safety = await inspect_fn(
                                        safety_sess,
                                        req_target,
                                        max_inactive_days=max_inactive_days,
                                    )
                                else:
                                    raw_safety = await inspect_fn(safety_sess, req_target)
                            except Exception as safety_exc:
                                if using_ro_safety:
                                    ro_preflight_disabled = True
                                    logger.warning(
                                        "RO preflight inspect_recipient_safety failed for %s (%s); disabling RO for batch",
                                        req_target,
                                        safety_exc,
                                    )
                                    raw_safety = None
                                else:
                                    err_kind_safety, _ = _classify_outreach_send_error(safety_exc)
                                    safety_blob = f"{safety_exc.__class__.__name__} {safety_exc}".casefold()
                                    if err_kind_safety == "account_dead" or (
                                        err_kind_safety == "account_transient"
                                        and (
                                            _extract_flood_wait_seconds(safety_exc) > 0
                                            or "floodwait" in safety_blob
                                            or "a wait of " in safety_blob
                                            or "peerflood" in safety_blob
                                            or "too many requests" in safety_blob
                                        )
                                    ):
                                        raise
                                    logger.debug(
                                        "inspect_recipient_safety skipped for %s: %s",
                                        req_target,
                                        safety_exc,
                                    )
                                    raw_safety = None
                            if isinstance(raw_safety, Mapping):
                                safety_info = dict(raw_safety)
                                if str(safety_info.get("bucket") or "").strip().lower() != "unknown":
                                    recipient_safety_cache[req_target] = safety_info
                            else:
                                safety_info = {
                                    "safe": True,
                                    "bucket": "unknown",
                                    "skip_reason": "",
                                }

                        if safety_info.get("safe") is False:
                            skip_reason = str(
                                safety_info.get("skip_reason")
                                or safety_info.get("bucket")
                                or "unsafe"
                            ).strip()
                            _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                            conn.execute(
                                """
                                UPDATE campaign_recipients
                                SET status = 'failed',
                                    error_text = ?,
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    f"{TG_RECIPIENT_SAFETY_SKIP_PREFIX}:{skip_reason}"[:300],
                                    now,
                                    rec["id"],
                                ),
                            )
                            conn.commit()
                            replied_skipped = True
                            break

                    # Pre-flight WhatsApp registration & profile check on Step 1 (step_idx == 0 ONLY!)
                    if (
                        acc_provider == "whatsapp"
                        and step_idx == 0
                        and use_gateway
                        and hasattr(active_gw, "inspect_wa_recipient")
                    ):
                        wa_phone_digits = re.sub(
                            r"\D", "", str(rec.get("phone") or dialog.get("phone") or "")
                        )
                        wa_target_phone = (
                            f"+{wa_phone_digits}"
                            if wa_phone_digits
                            else str(rec.get("phone") or dialog.get("phone") or "").strip()
                        )
                        if wa_target_phone:
                            wa_safety_info = wa_recipient_safety_cache.get(wa_target_phone)
                            if wa_safety_info is None:
                                raw_wa_safety = None
                                try:
                                    raw_wa_safety = await active_gw.inspect_wa_recipient(
                                        session_path, wa_target_phone
                                    )
                                except Exception as wa_insp_exc:
                                    if _is_wa_463_or_cooldown_error(wa_insp_exc):
                                        raise
                                    logger.debug(
                                        "inspect_wa_recipient fail-open for %s: %s",
                                        wa_target_phone,
                                        wa_insp_exc,
                                    )
                                    raw_wa_safety = None
                                if isinstance(raw_wa_safety, Mapping):
                                    wa_safety_info = dict(raw_wa_safety)
                                    if wa_safety_info.get("registered") is not None:
                                        wa_recipient_safety_cache[wa_target_phone] = wa_safety_info
                                else:
                                    wa_safety_info = {
                                        "phone": wa_target_phone,
                                        "registered": None,
                                        "tier": "unknown",
                                    }
                            if wa_safety_info.get("registered") is False:
                                _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                                wa_disp_digits = wa_phone_digits or re.sub(
                                    r"\D", "", wa_target_phone
                                )
                                wa_err = (
                                    f"{WA_RECIPIENT_UNREGISTERED_SKIP_PREFIX}: Номер +{wa_disp_digits} не зарегистрирован в WhatsApp"
                                    if wa_disp_digits
                                    else f"{WA_RECIPIENT_UNREGISTERED_SKIP_PREFIX}: Номер не зарегистрирован в WhatsApp"
                                )
                                conn.execute(
                                    """
                                    UPDATE campaign_recipients
                                    SET status = 'completed',
                                        error_text = ?,
                                        updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (wa_err[:300], now, rec["id"]),
                                )
                                conn.commit()
                                replied_skipped = True
                                break

                    # Before sending follow-up (step_idx >= 1), check live and cached messages for reply
                    if step_idx >= 1 and isinstance(dialog, dict) and safe_int(dialog.get("id")) is not None:
                        live_history_checked = False
                        live_has_out = False
                        if use_gateway and hasattr(active_gw, "fetch_messages"):
                            try:
                                fetched_msgs = await active_gw.fetch_messages(
                                    session_path, dialog["peer_id"], 10
                                )
                                if isinstance(fetched_msgs, list):
                                    live_history_checked = True
                                    live_has_out = any(
                                        str(m.get("direction") or "") == "out"
                                        for m in fetched_msgs
                                        if isinstance(m, dict)
                                    )
                                    if fetched_msgs:
                                        _cache_messages(
                                            conn,
                                            int(dialog["id"]),
                                            fetched_msgs,
                                            skip_reply_stop=True,
                                        )
                            except Exception as fetch_exc:
                                f_kind, _ = _classify_outreach_send_error(fetch_exc)
                                if f_kind in ("account_dead", "account_transient"):
                                    raise
                                f_blob = str(fetch_exc or "").casefold()
                                clean_un = str(rec.get("username") or "").strip().lstrip("@")
                                if clean_un and ("could not find the input entity" in f_blob or "peeruser" in f_blob):
                                    try:
                                        await active_gw.search_dialogs(session_path, f"@{clean_un}", limit=1)
                                        fetched_msgs = await active_gw.fetch_messages(
                                            session_path, dialog["peer_id"], 10
                                        )
                                        if isinstance(fetched_msgs, list):
                                            live_history_checked = True
                                            live_has_out = any(
                                                str(m.get("direction") or "") == "out"
                                                for m in fetched_msgs
                                                if isinstance(m, dict)
                                            )
                                            if fetched_msgs:
                                                _cache_messages(
                                                    conn,
                                                    int(dialog["id"]),
                                                    fetched_msgs,
                                                    skip_reply_stop=True,
                                                )
                                    except Exception as inner_exc:
                                        if _classify_outreach_send_error(inner_exc)[0] in ("account_dead", "account_transient"):
                                            raise
                        if safe_int(dialog.get("id")) is not None:
                            refreshed_dlg_row = conn.execute(
                                "SELECT * FROM dialogs WHERE id = ?", (safe_int(dialog.get("id")),)
                            ).fetchone()
                            if refreshed_dlg_row is not None:
                                refreshed_dlg = as_dict(refreshed_dlg_row)
                                if refreshed_dlg and safe_int(refreshed_dlg.get("id")) is not None:
                                    dialog = refreshed_dlg
                        if _dialog_has_client_reply(conn, dialog, rec):
                            _stop_outreach_from_dialog_sync(
                                conn,
                                rec,
                                dialog,
                                account_id=chosen_account_id,
                                notify=_dialog_is_unread_awaiting_reply(conn, dialog, rec),
                            )
                            conn.execute(
                                "UPDATE campaign_recipients SET status = 'replied', updated_at = ? WHERE id = ?",
                                (now, rec["id"]),
                            )
                            record_source_send_outcome(conn, rec, outcome="replied")
                            conn.commit()
                            replied_skipped = True
                            break
                        if live_history_checked and not live_has_out:
                            conn.execute(
                                """
                                UPDATE campaign_recipients
                                SET status = 'completed',
                                    error_text = 'Фоллоу-ап заблокирован: нет предыдущего сообщения в чате',
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (now, rec["id"]),
                            )
                            conn.commit()
                            replied_skipped = True
                            break
                        if _check_followup_already_sent_or_not_due(
                            rec,
                            step_idx,
                            effective_rendered_text,
                            clean_rec_uname,
                            real_rec_peer_id,
                            clean_rec_phone,
                            rec_lead_id,
                            now,
                            today_loop_iso,
                            dialog_id_val=int(dialog["id"]),
                        ):
                            replied_skipped = True
                            break

                    if use_phone_direct_primary and step_idx >= 1:
                        pd_sent_today = get_tg_phone_direct_sent_today(
                            conn, chosen_account_id, today=today_loop_iso
                        )
                        if pd_sent_today >= MAX_TG_PHONE_DIRECT_PER_ACCOUNT_DAY:
                            phone_direct_capped_accounts.add(chosen_account_id)
                            _release_followup_reservation(int(rec["id"]))
                            break

                    reserved_ok, res_acc, res_lim, res_sent = _reserve_account_send_slot(
                        conn,
                        chosen_account_id,
                        allow_spambot_warm=False,
                        today_iso=today_loop_iso,
                    )
                    if not reserved_ok:
                        if res_acc is not None:
                            chosen_state["raw"] = res_acc
                            if not is_account_eligible_for_outreach(
                                res_acc, allow_spambot_warm=False
                            )[0]:
                                if is_account_eligible_for_outreach(res_acc, allow_spambot_warm=True)[0]:
                                    chosen_state["spambot_warm_only"] = True
                                chosen_state["disabled"] = True
                        else:
                            chosen_state["disabled"] = True
                        chosen_state["daily_limit"] = res_lim
                        chosen_state["sent_today"] = max(int(chosen_state["sent_today"]), res_sent)
                        continue
                    slot_reserved = True

                    if step_idx == 0 and _is_ab_stratified_campaign(camp):
                        if not assigned_variant_key:
                            assigned_variant_key = assign_stratified_variant(
                                conn, int(campaign_id), chosen_account_id
                            )
                        if (assigned_variant_key or "").upper() == "B":
                            b_steps = (
                                _build_variant_b_steps(rec, provider=acc_provider)
                                if _should_render_egobreak_variant_b(camp, step, rec, step_idx=0)
                                else None
                            )
                            if b_steps is not None and b_steps[0]:
                                assigned_variant_key = "B"
                                effective_rendered_text = b_steps[0]
                                variant_b_steps_to_persist = b_steps
                            else:
                                # Never stamp variant_key='B' when Variant A copy is being sent
                                assigned_variant_key = "A"
                                variant_b_steps_to_persist = None
                        rec["variant_key"] = assigned_variant_key

                    if acc_provider == "whatsapp":
                        phone_digits = re.sub(
                            r"\D", "", str(rec.get("phone") or dialog.get("phone") or "")
                        )
                        peer_target = phone_digits or rec.get("telegram_user_id") or dialog["peer_id"]
                        if use_gateway:
                            send_kwargs: dict[str, Any] = {}
                            try:
                                import inspect as _inspect

                                sig_params = _inspect.signature(active_gw.send_message).parameters
                                accepts_var_kw = any(
                                    p.kind == _inspect.Parameter.VAR_KEYWORD
                                    for p in sig_params.values()
                                )
                                if accepts_var_kw or "is_cold_step1" in sig_params:
                                    send_kwargs["is_cold_step1"] = step_idx == 0
                                if accepts_var_kw or "account_row" in sig_params:
                                    send_kwargs["account_row"] = account_raw
                                if accepts_var_kw or "conn" in sig_params:
                                    send_kwargs["conn"] = conn
                            except (TypeError, ValueError):
                                send_kwargs = {}
                            sent = await active_gw.send_message(
                                session_path,
                                peer_target,
                                effective_rendered_text,
                                **send_kwargs,
                            )
                            tg_mid = int(sent["telegram_message_id"])
                            sent_at = str(sent.get("sent_at") or now)
                        else:
                            next_row = conn.execute(
                                "SELECT COALESCE(MAX(telegram_message_id), 9000) + 1 AS next_id FROM messages WHERE dialog_id = ?",
                                (dialog["id"],),
                            ).fetchone()
                            tg_mid = int(next_row["next_id"])
                            sent_at = now
                        if step_idx == 0:
                            chosen_state["wa_last_cold_dt"] = eff_now_dt
                    else:
                        next_step_order = step_idx + 1
                        if use_gateway:
                            used_phone_direct = False
                            raw_contact_name = str(rec.get("first_name") or rec.get("name") or "").strip()
                            contact_first_name = raw_contact_name.split()[0] if raw_contact_name else ""
                            if use_phone_direct_primary:
                                sent = await _tg_send_with_timeout_retry(
                                    lambda: active_gw.send_message_by_phone(
                                        session_path,
                                        rec_e164,
                                        effective_rendered_text,
                                        first_name=contact_first_name,
                                        image_path=effective_step_image_url,
                                    )
                                )
                                used_phone_direct = True
                            else:
                                peer_target = (
                                    f"@{rec['username']}"
                                    if (_is_synthetic_peer_id(dialog["peer_id"]) and rec.get("username"))
                                    else dialog["peer_id"]
                                )
                                target_entity = peer_target
                                _rec_extra_hist = _extract_extra_fields(rec)
                                _rec_allow_reengage = (
                                    str(_rec_extra_hist.get("allow_reengage_unread") or "").strip().lower()
                                    in ("1", "true", "yes")
                                )
                                should_prewarm = next_step_order == 1
                                should_check_prior = (step_idx >= 1) or (not _rec_allow_reengage)
                                first_outreach_at_iso: str | None = None
                                if step_idx >= 1:
                                    if dialog and dialog.get("id") is not None and _table_exists_outreach(conn, "messages"):
                                        first_row = conn.execute(
                                            """
                                            SELECT MIN(sent_at) AS first_sent
                                            FROM messages
                                            WHERE dialog_id = ? AND direction = 'out' AND deleted_at IS NULL
                                            """,
                                            (dialog["id"],),
                                        ).fetchone()
                                        if first_row and first_row["first_sent"]:
                                            first_outreach_at_iso = str(first_row["first_sent"])
                                    if not first_outreach_at_iso:
                                        first_outreach_at_iso = str(
                                            rec.get("created_at") or rec.get("last_sent_at") or ""
                                        ).strip() or None

                                if should_check_prior or should_prewarm:
                                    prior_history_has = False
                                    prior_history_reason = ""

                                    async def _do_prior_check_and_prewarm() -> tuple[bool, str]:
                                        client = await _resolve_telethon_client_for_prewarm(
                                            active_gw, session_path
                                        )
                                        if client is None:
                                            return False, ""
                                        if should_check_prior:
                                            has_prior, p_reason = await _tg_check_prior_chat_history(
                                                client,
                                                target_entity,
                                                fallback_username=rec.get("username"),
                                                expected_outreach_steps=step_idx,
                                                first_outreach_at_iso=first_outreach_at_iso,
                                                allow_older_outreach=_rec_allow_reengage,
                                                timeout_sec=5.0,
                                            )
                                            if has_prior or p_reason == "check_timeout":
                                                return has_prior, p_reason
                                        if should_prewarm:
                                            try:
                                                await asyncio.wait_for(
                                                    prewarm_recipient_stories(client, target_entity),
                                                    timeout=PREWARM_STORIES_TIMEOUT_SEC,
                                                )
                                            except (asyncio.TimeoutError, TimeoutError):
                                                logger.warning(
                                                    "prewarm_recipient_stories timed out after %.2fs for %s on %s",
                                                    PREWARM_STORIES_TIMEOUT_SEC,
                                                    target_entity,
                                                    session_path,
                                                )
                                            except Exception as pre_exc:
                                                logger.debug(
                                                    "prewarm_recipient_stories skipped for %s: %s",
                                                    target_entity,
                                                    pre_exc,
                                                )
                                        return False, ""

                                    try:
                                        lock_fn = getattr(active_gw, "_session_lock", None)
                                        if callable(lock_fn):
                                            async with lock_fn(session_path):
                                                prior_history_has, prior_history_reason = await _do_prior_check_and_prewarm()
                                        else:
                                            prior_history_has, prior_history_reason = await _do_prior_check_and_prewarm()
                                    except (asyncio.TimeoutError, TimeoutError):
                                        logger.warning(
                                            "prior check/prewarm timed out for %s on %s",
                                            target_entity,
                                            session_path,
                                        )
                                    except Exception as pre_exc:
                                        logger.debug(
                                            "prior check/prewarm skipped for %s: %s",
                                            target_entity,
                                            pre_exc,
                                        )

                                    if prior_history_has:
                                        if slot_reserved:
                                            _release_account_send_slot(
                                                conn, chosen_account_id, today_iso=today_loop_iso
                                            )
                                            slot_reserved = False
                                        _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                                        conn.execute(
                                            """
                                            UPDATE campaign_recipients
                                            SET status = 'failed',
                                                error_text = 'global_stop:telegram:prior_tg_history',
                                                updated_at = ?
                                            WHERE id = ?
                                            """,
                                            (now, rec["id"]),
                                        )
                                        if rec_lead_id is not None and _table_exists_outreach(conn, "leads"):
                                            lcols_hist = _table_columns_set(conn, "leads")
                                            if "do_not_contact" in lcols_hist:
                                                conn.execute(
                                                    "UPDATE leads SET do_not_contact = 1, updated_at = ? WHERE id = ?",
                                                    (now, rec_lead_id),
                                                )
                                        _ensure_global_channel_stops_table(conn)
                                        hist_dom = _normalize_stop_domain(
                                            rec.get("company_domain"),
                                            rec.get("email"),
                                            rec.get("website") or rec.get("url"),
                                        )
                                        dup_stop = None
                                        stop_chk_clauses: list[str] = []
                                        stop_chk_params: list[Any] = []
                                        if rec_lead_id is not None:
                                            stop_chk_clauses.append("lead_id = ?")
                                            stop_chk_params.append(rec_lead_id)
                                        if clean_rec_uname:
                                            stop_chk_clauses.append("lower(trim(COALESCE(username, ''), '@')) = ?")
                                            stop_chk_params.append(clean_rec_uname)
                                        if hist_dom:
                                            stop_chk_clauses.append("lower(COALESCE(company_domain, '')) = ?")
                                            stop_chk_params.append(hist_dom)
                                        if stop_chk_clauses:
                                            dup_stop = conn.execute(
                                                f"SELECT id FROM global_channel_stops WHERE reason = 'prior_tg_history' AND ({' OR '.join(stop_chk_clauses)}) LIMIT 1",
                                                stop_chk_params,
                                            ).fetchone()
                                        if dup_stop is None:
                                            conn.execute(
                                                """
                                                INSERT INTO global_channel_stops (
                                                    lead_id, email, username, phone, x_handle,
                                                    company_domain, linkedin_url, source_channel, reason, created_at
                                                ) VALUES (?, NULL, ?, ?, NULL, ?, NULL, 'telegram', 'prior_tg_history', ?)
                                                """,
                                                (
                                                    rec_lead_id,
                                                    clean_rec_uname or None,
                                                    clean_rec_phone or None,
                                                    hist_dom or None,
                                                    now,
                                                ),
                                            )
                                        conn.commit()
                                        replied_skipped = True
                                        break
                                    if prior_history_reason == "check_timeout":
                                        if slot_reserved:
                                            _release_account_send_slot(
                                                conn, chosen_account_id, today_iso=today_loop_iso
                                            )
                                            slot_reserved = False
                                        _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                                        replied_skipped = True
                                        break
                                try:
                                    sent = await _tg_send_with_timeout_retry(
                                        lambda: _tg_send_with_username_fallback(
                                            active_gw,
                                            session_path,
                                            peer_target,
                                            effective_rendered_text,
                                            effective_step_image_url,
                                            rec.get("username"),
                                        )
                                    )
                                except Exception as send_exc:
                                    if (
                                        rec_e164
                                        and hasattr(active_gw, "send_message_by_phone")
                                        and _is_tg_entity_resolution_error(send_exc)
                                        and _guard_is_phone_direct_allowed_on_account(account_raw)[0]
                                    ):
                                        pd_sent_today = get_tg_phone_direct_sent_today(
                                            conn, chosen_account_id, today=today_loop_iso
                                        )
                                        if pd_sent_today >= MAX_TG_PHONE_DIRECT_PER_ACCOUNT_DAY:
                                            if slot_reserved:
                                                _release_account_send_slot(
                                                    conn,
                                                    chosen_account_id,
                                                    today_iso=today_loop_iso,
                                                )
                                                slot_reserved = False
                                            _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                                            phone_direct_capped_accounts.add(chosen_account_id)
                                            if step_idx >= 1:
                                                _release_followup_reservation(int(rec["id"]))
                                                break
                                            continue
                                        sent = await _tg_send_with_timeout_retry(
                                            lambda: active_gw.send_message_by_phone(
                                                session_path,
                                                rec_e164,
                                                effective_rendered_text,
                                                first_name=contact_first_name,
                                                image_path=effective_step_image_url,
                                            )
                                        )
                                        used_phone_direct = True
                                    else:
                                        raise
                            if used_phone_direct:
                                _increment_tg_phone_direct_sent_today(
                                    conn, chosen_account_id, today=today_loop_iso
                                )
                                dialog = _sync_tg_phone_direct_identity(
                                    conn,
                                    account_id=chosen_account_id,
                                    dialog=dialog,
                                    rec=rec,
                                    sent_res=sent,
                                    now_ts=now,
                                )
                            tg_mid = int(sent["telegram_message_id"])
                            sent_at = str(sent.get("sent_at") or now)
                        else:
                            next_row = conn.execute(
                                "SELECT COALESCE(MAX(telegram_message_id), 9000) + 1 AS next_id FROM messages WHERE dialog_id = ?",
                                (dialog["id"],),
                            ).fetchone()
                            tg_mid = int(next_row["next_id"])
                            sent_at = now
                    sent_this_recipient = True
                    slot_reserved = False
                    break
                except Exception as exc:
                    if slot_reserved:
                        _release_account_send_slot(conn, chosen_account_id, today_iso=today_loop_iso)
                        slot_reserved = False
                    exc_blob_low = f"{exc.__class__.__name__} {exc}".casefold()
                    if acc_provider == "telegram" and (
                        "allow_payment_required" in exc_blob_low
                        or "paid_stars" in exc_blob_low
                        or "tg_paid_stars" in exc_blob_low
                    ):
                        _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                        m_stars = re.search(r"allow_payment_required_(\d+)", exc_blob_low)
                        stars_amt = int(m_stars.group(1)) if m_stars else 0
                        conn.execute(
                            """
                            UPDATE campaign_recipients
                            SET status = 'failed',
                                error_text = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (TG_PAID_STARS_REROUTED_ERROR, now, rec["id"]),
                        )
                        _enqueue_paid_stars_multichannel_fallback(
                            conn, rec, stars_amount=stars_amt, now_iso=now
                        )
                        conn.commit()
                        _release_followup_reservation(int(rec["id"]))
                        replied_skipped = True
                        break
                    if (
                        acc_provider == "telegram"
                        and step_idx == 0
                        and "privacy_premium_required" in exc_blob_low
                    ):
                        _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                        recipient_excluded_accounts.add(chosen_account_id)
                        premium_required_for_rec = True
                        rotated_after_failure = True
                        continue
                    if (
                        acc_provider == "telegram"
                        and use_gateway
                        and hasattr(active_gw, "probe_spambot")
                        and _is_spambot_or_peerflood_error(exc)
                    ):
                        cache_key = _spambot_cache_key(conn, chosen_account_id, session_path)
                        now_mono = time.monotonic()
                        eff_now_ts = eff_now_dt.timestamp()
                        cached_sb = _SPAMBOT_PROBE_CACHE.get(cache_key)
                        last_probe_ts = get_spambot_last_probe_ts(conn, chosen_account_id)
                        cached_until_expired = False
                        if cached_sb is not None and isinstance(cached_sb[1], dict):
                            cu_dt = _parse_iso_dt(cached_sb[1].get("limited_until_utc"))
                            if cu_dt is not None and cu_dt <= eff_now_dt:
                                cached_until_expired = True
                        within_mem_cache = (
                            cached_sb is not None
                            and not cached_until_expired
                            and (now_mono - cached_sb[0]) < _SPAMBOT_PROBE_COOLDOWN_SEC
                        )
                        within_kv_cooldown = (
                            last_probe_ts is not None
                            and (eff_now_ts - last_probe_ts) < _SPAMBOT_PROBE_COOLDOWN_SEC
                        )
                        if within_mem_cache or (within_kv_cooldown and cached_sb is not None and not cached_until_expired):
                            sb_probe = cached_sb[1]
                            fresh_probe = False
                        elif within_kv_cooldown:
                            sb_probe = {
                                "ok": False,
                                "limited": None,
                                "limited_until_utc": None,
                                "reply_text": "",
                            }
                            fresh_probe = False
                        else:
                            set_spambot_last_probe_ts(conn, chosen_account_id, eff_now_ts)
                            try:
                                sb_probe = await _call_probe_spambot(
                                    active_gw, session_path, now_utc=eff_now_dt
                                )
                            except Exception as sb_exc:
                                logger.debug(
                                    "PeerFlood @SpamBot probe failed for acc=%s: %s",
                                    chosen_account_id,
                                    sb_exc,
                                )
                                sb_probe = {
                                    "ok": False,
                                    "limited": None,
                                    "limited_until_utc": None,
                                    "reply_text": str(sb_exc),
                                }
                            _SPAMBOT_PROBE_CACHE[cache_key] = (now_mono, sb_probe)
                            if sb_probe.get("limited") is None or sb_probe.get("ok") is False:
                                set_spambot_probe_backoff_until(
                                    conn,
                                    chosen_account_id,
                                    eff_now_ts + _SPAMBOT_UNKNOWN_COOLDOWN_SEC,
                                )
                            fresh_probe = True

                        if sb_probe.get("limited") is False and sb_probe.get("ok") is not False:
                            clear_account_cooldown(conn, chosen_account_id)
                            chosen_state["cooldown_until"] = None
                            if str(account_raw.get("health") or "") == "frozen":
                                clear_spambot_last_probe_ts(conn, chosen_account_id)
                                clear_spambot_probe_backoff_until(conn, chosen_account_id)
                                record_account_health_transition(conn, chosen_account_id, "active", None)
                                account_raw["health"] = "active"
                                account_raw["last_error"] = None
                                chosen_state["spambot_warm_only"] = False
                            if fresh_probe and chosen_account_id not in spambot_retried_accounts:
                                spambot_retried_accounts.add(chosen_account_id)
                                continue
                            _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                            recipient_excluded_accounts.add(chosen_account_id)
                            rotated_after_failure = True
                            if step_idx >= 1:
                                break
                            continue

                        if sb_probe.get("limited") is True:
                            _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                            chosen_state["spambot_warm_only"] = True
                            chosen_state["disabled"] = True
                            chosen_state["dead"] = True
                            until_str = sb_probe.get("limited_until_utc")
                            until_dt = _parse_iso_dt(until_str) if until_str else None
                            if until_dt is not None and until_dt > eff_now_dt:
                                chosen_state["cooldown_until"] = set_account_cooldown_until(
                                    conn, chosen_account_id, until_str
                                )
                                set_spambot_probe_backoff_until(
                                    conn, chosen_account_id, until_dt.timestamp()
                                )
                            else:
                                set_spambot_probe_backoff_until(
                                    conn,
                                    chosen_account_id,
                                    eff_now_ts + _SPAMBOT_WARM_RECHECK_SEC,
                                )
                            rotated_after_failure = True
                            reply_snip = str(sb_probe.get("reply_text") or "").strip()
                            err_str = format_spambot_last_error(
                                reply_snip,
                                limited_until_utc=until_str,
                                fallback=str(exc),
                                max_len=500,
                            )
                            if (
                                fresh_probe
                                or str(account_raw.get("health") or "") != "frozen"
                                or str(account_raw.get("last_error") or "") != err_str
                            ):
                                record_account_health_transition(conn, chosen_account_id, "frozen", err_str)
                            if not until_str:
                                _guard_failover_dead_account_pending(conn, chosen_account_id, now_iso=now)
                            record_source_send_outcome(conn, rec, outcome="spambot_hit")
                            if step_idx >= 1:
                                break
                            continue

                        # Unknown/failed @SpamBot probe (or restart inside 30m probe cooldown):
                        # pause account without overwriting an existing @SpamBot last_error or
                        # falsely freezing an active account on a transient probe timeout.
                        _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                        chosen_state["disabled"] = True
                        if (
                            str(account_raw.get("health") or "") == "frozen"
                            and _is_spambot_restriction_error(account_raw.get("last_error"))
                        ):
                            chosen_state["spambot_warm_only"] = True
                            chosen_state["dead"] = True
                        else:
                            chosen_state["cooldown_until"] = set_account_cooldown(
                                conn,
                                chosen_account_id,
                                _SPAMBOT_PROBE_COOLDOWN_SEC,
                                now_dt=eff_now_dt,
                            )
                        rotated_after_failure = True
                        if step_idx >= 1:
                            break
                        continue

                    if acc_provider == "telegram" and _is_tg_send_timeout_error(exc):
                        other_healthy_avail = [
                            st for st in available if st["id"] != chosen_account_id
                        ]
                        if step_idx == 0 and other_healthy_avail:
                            chosen_state["disabled"] = True
                            rotated_after_failure = True
                            _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                            cd_until = set_account_cooldown(
                                conn, chosen_account_id, 120, now_iso=now, now_dt=now_dt
                            )
                            chosen_state["cooldown_until"] = cd_until
                            continue
                        _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                        conn.execute(
                            """
                            UPDATE campaign_recipients
                            SET status = 'failed', error_text = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (str(exc)[:300] or "Таймаут отправки в Telegram", now, rec["id"]),
                        )
                        conn.commit()
                        _release_followup_reservation(int(rec["id"]))
                        failed_in_batch += 1
                        break

                    err_kind, err_health = _classify_outreach_send_error(exc)
                    if err_kind in ("account_dead", "account_transient"):
                        chosen_state["disabled"] = True
                        rotated_after_failure = True
                        _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                        conn.commit()
                        if err_kind == "account_transient":
                            wait_sec = _extract_flood_wait_seconds(exc)
                            cd_until = set_account_cooldown(
                                conn, chosen_account_id, wait_sec, now_iso=now, now_dt=now_dt
                            )
                            chosen_state["cooldown_until"] = cd_until
                            if active_gw is not None and hasattr(active_gw, "invalidate_proxy"):
                                try:
                                    active_gw.invalidate_proxy(session_path)
                                    active_gw.invalidate_proxy(chosen_account_id)
                                except Exception:
                                    pass
                        elif err_kind == "account_dead":
                            chosen_state["dead"] = True
                            err_str = str(exc)[:300]
                            is_wa_463 = acc_provider == "whatsapp" and _is_wa_463_or_cooldown_error(exc)
                            if is_wa_463:
                                chosen_state["wa_cold_blocked"] = True
                            record_account_health_transition(conn, chosen_account_id, err_health, err_str)
                            has_timed_cd = (
                                err_health == "frozen"
                                and get_account_cooldown_until(conn, chosen_account_id, now_dt=eff_now_dt) is not None
                            )
                            if err_health in ("unauthorized", "frozen", "banned", "dead") and not has_timed_cd:
                                _guard_failover_dead_account_pending(conn, chosen_account_id, now_iso=now)
                            if err_health in ("unauthorized", "banned"):
                                for rid_k, (r_aid, _) in list(reserved_rec_to_acc.items()):
                                    if r_aid == chosen_account_id:
                                        _release_followup_reservation(rid_k)
                                heal_orphaned_followups_from_dead_accounts(conn, int(campaign_id))
                            is_spambot_only = any(
                                m in err_str.casefold()
                                for m in ("spambot", "cannot message non-contacts", "peerspam", "spam-reported")
                            )
                            if is_spambot_only:
                                record_source_send_outcome(conn, rec, outcome="spambot_hit")
                            if not is_spambot_only and active_gw is not None and hasattr(active_gw, "_close"):
                                try:
                                    await active_gw._close(session_path)
                                except Exception:
                                    pass
                        if step_idx >= 1:
                            break
                        continue

                    is_unregistered_wa = "не зарегистрирован в whatsapp" in str(exc or "").casefold()
                    if is_unregistered_wa or (use_phone_direct_primary and _is_invalid_recipient_error(exc)):
                        _cleanup_empty_step0_dialog(conn, step_idx, dialog)
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET status = ?, error_text = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            "completed" if is_unregistered_wa else "failed",
                            "Номер не зарегистрирован в WhatsApp" if is_unregistered_wa else str(exc)[:300],
                            now,
                            rec["id"],
                        ),
                    )
                    if not is_unregistered_wa:
                        record_source_send_outcome(conn, rec, outcome="rejected_or_blocked")
                    conn.commit()
                    _release_followup_reservation(int(rec["id"]))
                    if not is_unregistered_wa and not _is_invalid_recipient_error(exc):
                        failed_in_batch += 1
                    break
                finally:
                    if session_lease_acquired:
                        try:
                            release_single_session_lease(
                                conn,
                                chosen_account_id,
                                owner_id=session_lease_owner,
                            )
                        except Exception as rel_exc:
                            logger.debug(
                                "release_single_session_lease failed for acc=%s: %s",
                                chosen_account_id,
                                rel_exc,
                            )

            if no_accounts_left or no_new_lead_quota_left:
                break
            if replied_skipped:
                _release_followup_reservation(int(rec["id"]))
                continue
            if not sent_this_recipient:
                continue

            stored_media_url = None if acc_provider == "whatsapp" else effective_step_image_url
            stored_media_type = "photo" if stored_media_url else None
            from app.telegram_gateway import render_formatted_html

            rendered_html = render_formatted_html(effective_rendered_text, None)
            conn.execute(
                """
                INSERT INTO messages (
                    dialog_id, telegram_message_id, direction, text, media_url,
                    media_type, formatted_html, sent_at,
                    reply_to_telegram_message_id, created_at, updated_at
                ) VALUES (?, ?, 'out', ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    dialog["id"],
                    tg_mid,
                    effective_rendered_text,
                    stored_media_url,
                    stored_media_type,
                    rendered_html,
                    sent_at,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE dialogs
                SET last_message_at = ?, last_message_preview = ?, last_from_peer = 0, updated_at = ?
                WHERE id = ?
                """,
                (sent_at, effective_rendered_text[:120], now, dialog["id"]),
            )
            chosen_state["sent_today"] += 1
            chosen_state["sent_in_batch"] += 1
            if acc_provider == "whatsapp" and not is_demo_session:
                chosen_state["wa_last_cold_dt"] = _parse_iso_dt(sent_at) or eff_now_dt
                if os.environ.get("CRMTG_FORCE_NO_JITTER") != "1":
                    chosen_state["wa_cold_blocked"] = True
            elif (
                acc_provider == "telegram"
                and pace_across_schedule
                and not is_demo_session
            ):
                chosen_state["tg_last_cold_dt"] = _parse_iso_dt(sent_at) or eff_now_dt
                if (
                    os.environ.get("CRMTG_FORCE_NO_JITTER") != "1"
                    and _tg_cold_interval_seconds(chosen_account_id, sent_at or now) > 0
                ):
                    chosen_state["tg_cold_blocked"] = True
            sent_by_account[str(chosen_account_id)] = sent_by_account.get(str(chosen_account_id), 0) + 1
            if step_idx == 0:
                record_source_send_outcome(conn, rec, outcome="sent")
            _release_followup_reservation(int(rec["id"]))

            next_step = step_idx + 1
            next_status = "completed" if next_step >= len(steps) else "in_progress"
            if respect_delays and next_status == "in_progress":
                rem_slots = _count_followup_slots_due_today(
                    steps, next_step, sent_at, now, today_loop_iso
                )
                _add_current_camp_reservation(int(rec["id"]), chosen_account_id, rem_slots)
            pinned_sent_acc = (
                chosen_account_id
                if step_idx == 0
                else int(rec.get("sent_account_id") or chosen_account_id)
            )
            if (
                variant_b_steps_to_persist is not None
                and (assigned_variant_key or "").upper() == "B"
                and _ensure_variant_key_column(conn)
            ):
                b_s1, b_s2, b_s3 = variant_b_steps_to_persist
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET current_step = ?,
                        status = ?,
                        assigned_account_id = ?,
                        sent_account_id = ?,
                        variant_key = ?,
                        step1_text = COALESCE(NULLIF(?, ''), step1_text),
                        step2_text = COALESCE(NULLIF(?, ''), step2_text),
                        step3_text = COALESCE(NULLIF(?, ''), step3_text),
                        last_sent_at = ?,
                        error_text = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_step,
                        next_status,
                        chosen_account_id,
                        pinned_sent_acc,
                        "B",
                        b_s1,
                        b_s2,
                        b_s3,
                        sent_at,
                        now,
                        rec["id"],
                    ),
                )
                if b_s1:
                    rec["step1_text"] = b_s1
                if b_s2:
                    rec["step2_text"] = b_s2
                if b_s3:
                    rec["step3_text"] = b_s3
            elif assigned_variant_key and _ensure_variant_key_column(conn):
                vk_expr = (
                    "?"
                    if step_idx == 0
                    else "COALESCE(NULLIF(trim(COALESCE(variant_key, '')), ''), ?)"
                )
                conn.execute(
                    f"""
                    UPDATE campaign_recipients
                    SET current_step = ?,
                        status = ?,
                        assigned_account_id = ?,
                        sent_account_id = ?,
                        variant_key = {vk_expr},
                        last_sent_at = ?,
                        error_text = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_step,
                        next_status,
                        chosen_account_id,
                        pinned_sent_acc,
                        assigned_variant_key,
                        sent_at,
                        now,
                        rec["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET current_step = ?,
                        status = ?,
                        assigned_account_id = ?,
                        sent_account_id = ?,
                        last_sent_at = ?,
                        error_text = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_step,
                        next_status,
                        chosen_account_id,
                        pinned_sent_acc,
                        sent_at,
                        now,
                        rec["id"],
                    ),
                )
            # Immediate commit & cloud persistence dirty marker right after Step 0 (and every step) before any next-tick/jitter sleep
            _mark_cloud_persistence_dirty(conn, now)
            if rec.get("lead_id"):
                if next_step < len(steps):
                    next_delay_h = int(steps[next_step].get("delay_hours") or 0)
                    lead_next_step = f"Отправлен шаг {next_step}/{len(steps)} · след. фоллоу-ап через {next_delay_h}ч"
                else:
                    lead_next_step = f"Отправлены все {len(steps)} шага рассылки"
                try:
                    conn.execute(
                        """
                        UPDATE leads
                        SET account_id = ?,
                            dialog_id = CASE WHEN account_id IS NULL OR account_id != ? THEN ? ELSE COALESCE(dialog_id, ?) END,
                            status = CASE WHEN status = 'new' THEN 'waiting' ELSE status END,
                            next_step = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            chosen_account_id,
                            chosen_account_id,
                            dialog["id"],
                            dialog["id"],
                            lead_next_step,
                            now,
                            int(rec["lead_id"]),
                        ),
                    )
                except sqlite3.IntegrityError:
                    conn.execute(
                        """
                        UPDATE leads
                        SET dialog_id = COALESCE(dialog_id, ?),
                            status = CASE WHEN status = 'new' THEN 'waiting' ELSE status END,
                            next_step = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (dialog["id"], lead_next_step, now, int(rec["lead_id"])),
                    )
                chosen_acc_uname = _clean_handle(account_raw.get("telegram_username"))
                event_title = f"Отправлен шаг {next_step}/{len(steps)} кампании «{camp['name']}»"
                if chosen_acc_uname:
                    event_title += f" с @{chosen_acc_uname}"
                _record_lead_event_safe(
                    conn,
                    lead_id=int(rec["lead_id"]),
                    event_type="outreach_sent",
                    title=event_title,
                    meta={
                        "campaign_id": campaign_id,
                        "campaign_name": camp["name"],
                        "step": next_step,
                        "total_steps": len(steps),
                        "account_id": chosen_account_id,
                        "account_username": chosen_acc_uname,
                        "preview": effective_rendered_text[:120],
                    },
                    now=now,
                )
            sent_count += 1

        remaining_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM campaign_recipients
            WHERE campaign_id = ?
              AND status IN ('pending', 'in_progress')
              AND current_step < ?
            """,
            (campaign_id, len(steps)),
        ).fetchone()
        remaining_active = int(remaining_row["cnt"] or 0)
        new_camp_status = "completed" if remaining_active == 0 and camp["total_recipients"] > 0 else "running"
        conn.execute(
            "UPDATE campaigns SET status = ?, updated_at = ? WHERE id = ?",
            (new_camp_status, utc_now(), campaign_id),
        )
        conn.commit()

        primary_account_id = connected_states[0]["id"]
        updated_campaign = get_campaign(conn, campaign_id)
        updated_account = public_account(load_account(conn, primary_account_id))
        return {
            "sent": sent_count,
            "sent_by_account": sent_by_account,
            "jitter_delays_ms": jitter_delays_ms,
            "limit_reached": sent_count > 0 and sent_count == effective_quota,
            "remaining": remaining_active,
            "campaign": updated_campaign,
            "account": updated_account,
        }


async def run_autopilot_tick(
    conn,
    gateway=None,
    wa_gateway=None,
    now_dt: datetime | None = None,
    max_send_per_campaign: int = 1,
    respect_delays: bool = True,
    jitter_range: tuple[float, float] | None = (0.01, 0.05),
    force: bool = False,
    now: datetime | None = None,
    max_per_campaign: int | None = None,
) -> dict:
    effective_now = now_dt if now_dt is not None else now
    effective_max = int(max_per_campaign) if max_per_campaign is not None else int(max_send_per_campaign)
    tick_iso = (
        effective_now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if isinstance(effective_now, datetime) and effective_now.tzinfo is not None
        else (
            effective_now.strftime("%Y-%m-%dT%H:%M:%SZ")
            if isinstance(effective_now, datetime)
            else utc_now()
        )
    )
    def _start_tick() -> tuple[bool, bool, dict | None]:
        if hasattr(conn, "transaction"):
            with conn.transaction():
                _set_kv(conn, "outreach_autopilot_last_tick", tick_iso)
        else:
            try:
                _set_kv(conn, "outreach_autopilot_last_tick", tick_iso)
                conn.commit()
            except Exception:
                if getattr(conn, "in_transaction", False):
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                raise

        sched = get_outreach_schedule(conn, now_dt=effective_now)
        enabled_local = bool(sched["autopilot_enabled"])
        within_local = bool(sched["within_window"])

        if not enabled_local and not force:
            return (
                False,
                within_local,
                {
                    "ok": True,
                    "ran": False,
                    "enabled": False,
                    "within_schedule": within_local,
                    "reason": "autopilot_disabled",
                    "campaigns_checked": 0,
                    "sent": 0,
                    "results": [],
                    "campaigns": [],
                    "status": get_autopilot_status(conn, now_dt=effective_now),
                },
            )

        if not within_local and not force:
            return (
                enabled_local,
                False,
                {
                    "ok": True,
                    "ran": False,
                    "enabled": enabled_local,
                    "within_schedule": False,
                    "reason": "outside_schedule",
                    "campaigns_checked": 0,
                    "sent": 0,
                    "results": [],
                    "campaigns": [],
                    "status": get_autopilot_status(conn, now_dt=effective_now),
                },
            )

        return enabled_local, within_local, None

    enabled, within_window, early_res = await _run_db_off_loop(conn, _start_tick)
    if early_res is not None:
        return early_res

    from app.hygiene import heal_crm_hygiene

    def _preflight_tick() -> tuple[list[int], list, list[dict[str, Any]]]:
        heal_crm_hygiene(conn)
        heal_transient_failed_recipients(conn)
        heal_orphaned_followups_from_dead_accounts(conn)
        dead_acc_rows = conn.execute(
            """
            SELECT DISTINCT a.id, a.status, a.health
            FROM accounts a
            JOIN campaign_recipients cr ON cr.assigned_account_id = a.id
            WHERE (a.status != 'connected' OR COALESCE(a.health, 'active') IN ('unauthorized', 'banned', 'frozen', 'dead'))
              AND COALESCE(cr.current_step, 0) = 0
              AND cr.status IN ('pending', 'queued')
            """
        ).fetchall()
        for drow in dead_acc_rows:
            d_aid = int(drow["id"])
            d_status = str(drow["status"] or "").strip().lower()
            d_health = str(drow["health"] or "active").strip().lower()
            if (
                d_status == "connected"
                and d_health == "frozen"
                and get_account_cooldown_until(conn, d_aid, now_dt=effective_now) is not None
            ):
                continue
            _guard_failover_dead_account_pending(conn, d_aid, now_iso=tick_iso)
        unread_cooled = _maybe_run_unread_drop_cooldown(conn, now_dt=effective_now)
        a2a_pairs = _maybe_plan_a2a_warmup_tick(conn, now_dt=effective_now)
        promote_due_secondary_contacts(conn, now=tick_iso)
        raw_running = conn.execute(
            "SELECT id, name FROM campaigns WHERE status = 'running' ORDER BY id"
        ).fetchall()
        running_list = [
            as_dict(r)
            if isinstance(r, sqlite3.Row)
            else (dict(r) if isinstance(r, Mapping) else {"id": r[0], "name": r[1]})
            for r in raw_running
        ]
        return unread_cooled, a2a_pairs, running_list

    unread_drop_cooled_ids, a2a_warmup_pairs, running_rows = await _run_db_off_loop(
        conn, _preflight_tick
    )

    await _maybe_auto_heal_expired_spambot_accounts(
        conn, gateway, now_dt=effective_now
    )

    total_sent = 0
    results = []
    for crow in running_rows:
        cid = int(crow["id"])
        try:
            batch_res = await run_campaign_batch(
                conn,
                cid,
                gateway=gateway,
                max_send=effective_max,
                respect_delays=respect_delays,
                wa_gateway=wa_gateway,
                jitter_range=jitter_range,
                pace_across_schedule=True,
                now_dt=effective_now,
            )
            sent_now = int(batch_res.get("sent") or 0)
            total_sent += sent_now
            results.append(
                {
                    "campaign_id": cid,
                    "campaign_name": crow["name"],
                    "sent": sent_now,
                    "sent_by_account": batch_res.get("sent_by_account") or {},
                    "jitter_delays_ms": batch_res.get("jitter_delays_ms") or [],
                    "remaining": batch_res.get("remaining"),
                    "limit_reached": batch_res.get("limit_reached", False),
                }
            )
        except ValueError as exc:
            with locked_conn(conn):
                if getattr(conn, "in_transaction", False):
                    try:
                        conn.rollback()
                    except Exception:
                        pass
            results.append(
                {
                    "campaign_id": cid,
                    "campaign_name": crow["name"],
                    "sent": 0,
                    "limit_reached": "лимит" in str(exc).lower(),
                    "skipped_reason": str(exc),
                }
            )
        except Exception as exc:
            with locked_conn(conn):
                if getattr(conn, "in_transaction", False):
                    try:
                        conn.rollback()
                    except Exception:
                        pass
            results.append(
                {
                    "campaign_id": cid,
                    "campaign_name": crow["name"],
                    "sent": 0,
                    "skipped_reason": str(exc),
                }
            )

    slo_watchdog = await _run_db_off_loop(
        conn,
        check_outreach_slo_watchdog,
        conn,
        now_dt=effective_now,
        use_lock=False,
    )
    status_snapshot = await _run_db_off_loop(
        conn,
        get_autopilot_status,
        conn,
        now_dt=effective_now,
    )
    return {
        "ok": True,
        "ran": True,
        "enabled": enabled,
        "within_schedule": within_window,
        "reason": "completed",
        "campaigns_checked": len(running_rows),
        "sent": total_sent,
        "results": results,
        "campaigns": results,
        "unread_drop_cooled_ids": unread_drop_cooled_ids,
        "a2a_warmup_pairs": a2a_warmup_pairs,
        "slo_watchdog": slo_watchdog,
        "status": status_snapshot,
    }


def check_outreach_slo_watchdog(
    conn,
    *,
    now_dt: datetime | None = None,
    min_healthy_accounts: int = 5,
    silence_minutes: int = 90,
    opener=None,
) -> dict:
    eff_now = now_dt if isinstance(now_dt, datetime) else _parse_iso_dt(utc_now())
    if eff_now is None:
        eff_now = datetime.now(timezone.utc)
    elif eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    else:
        eff_now = eff_now.astimezone(timezone.utc)

    today_utc_str = eff_now.strftime("%Y-%m-%d")
    kv_min_healthy = _get_kv(conn, "outreach_min_healthy_accounts", None)
    eff_min_healthy = int(min_healthy_accounts)
    if kv_min_healthy and min_healthy_accounts == 5:
        try:
            eff_min_healthy = max(1, int(kv_min_healthy))
        except (TypeError, ValueError):
            pass

    sched = get_outreach_schedule(conn, now_dt=eff_now)
    tz_name = str(sched.get("timezone") or "UTC").strip() or "UTC"
    try:
        tz_obj = ZoneInfo(tz_name)
    except Exception:
        tz_obj = timezone.utc

    local_dt = eff_now.astimezone(tz_obj)
    day_key = WEEKDAY_KEYS[local_dt.weekday()]
    days = sched.get("days") if isinstance(sched.get("days"), dict) else DEFAULT_SCHEDULE_DAYS
    today_cfg = days.get(day_key) if isinstance(days.get(day_key), dict) else DEFAULT_SCHEDULE_DAYS[day_key]
    start_min = _parse_hhmm(str(today_cfg.get("start") or "09:00").strip(), 9 * 60)
    end_min = _parse_hhmm(str(today_cfg.get("end") or "18:00").strip(), 18 * 60)
    cur_min = local_dt.hour * 60 + local_dt.minute
    if start_min < end_min:
        window_minutes = max(1, end_min - start_min)
        elapsed_minutes = max(0, min(window_minutes, cur_min - start_min))
    else:
        window_minutes = max(1, (1440 - start_min) + end_min)
        raw_elapsed = (cur_min - start_min) if cur_min >= start_min else ((1440 - start_min) + cur_min)
        elapsed_minutes = max(0, min(window_minutes, raw_elapsed))

    within_window = bool(sched.get("within_window"))

    acc_sent_row = conn.execute(
        """
        SELECT COALESCE(SUM(CASE WHEN sent_date = ? THEN COALESCE(sent_today, 0) ELSE 0 END), 0)
        FROM accounts
        WHERE status = 'connected'
        """,
        (today_utc_str,),
    ).fetchone()
    acc_sent_today = int(acc_sent_row[0] or 0) if acc_sent_row is not None else 0

    rec_sent_row = conn.execute(
        """
        SELECT COUNT(*) FROM campaign_recipients
        WHERE substr(COALESCE(last_sent_at, ''), 1, 10) = ?
        """,
        (today_utc_str,),
    ).fetchone()
    rec_sent_today = int(rec_sent_row[0] or 0) if rec_sent_row is not None else 0
    sent_today_total = max(acc_sent_today, rec_sent_today)

    pending_row = conn.execute(
        """
        SELECT COUNT(*)
        FROM campaign_recipients cr
        JOIN campaigns c ON c.id = cr.campaign_id
        WHERE c.status = 'running' AND cr.status = 'pending'
        """
    ).fetchone()
    running_pending_count = int(pending_row[0] or 0) if pending_row is not None else 0

    tg_counts = conn.execute(
        """
        SELECT
            COUNT(*) AS connected_cnt,
            COALESCE(SUM(CASE WHEN COALESCE(health, 'active') = 'active' THEN 1 ELSE 0 END), 0) AS healthy_cnt
        FROM accounts
        WHERE COALESCE(provider, 'telegram') = 'telegram' AND status = 'connected'
        """
    ).fetchone()
    connected_tg = int(tg_counts[0] or 0) if tg_counts is not None else 0
    healthy_tg = int(tg_counts[1] or 0) if tg_counts is not None else 0

    reasons: list[str] = []
    if (
        within_window
        and elapsed_minutes >= int(silence_minutes)
        and running_pending_count > 0
        and sent_today_total == 0
    ):
        reasons.append(
            f"outreach_silence: прошло {elapsed_minutes} мин от старта окна, pending={running_pending_count}, sent_today_total=0"
        )
    if connected_tg >= eff_min_healthy and healthy_tg < eff_min_healthy:
        reasons.append(
            f"healthy_accounts_drop: активных TG-аккаунтов {healthy_tg}/{connected_tg} (< {eff_min_healthy})"
        )

    if not reasons:
        return {
            "ok": True,
            "alert_triggered": False,
            "reasons": [],
            "sent_today_total": sent_today_total,
            "running_pending": running_pending_count,
            "healthy_accounts": healthy_tg,
            "connected_accounts": connected_tg,
            "elapsed_window_minutes": elapsed_minutes,
        }

    alert_kv_key = "outreach_slo_watchdog_alert_day"
    last_alert_day = str(_get_kv(conn, alert_kv_key, "") or "").strip()
    if last_alert_day == today_utc_str:
        return {
            "ok": False,
            "alert_triggered": False,
            "already_alerted_today": True,
            "reasons": reasons,
            "sent_today_total": sent_today_total,
            "running_pending": running_pending_count,
            "healthy_accounts": healthy_tg,
            "connected_accounts": connected_tg,
            "elapsed_window_minutes": elapsed_minutes,
        }

    alert_triggered = False
    alert_text = (
        "🚨 SLO Watchdog рассылки SoftUGC:\n"
        + "\n".join(f"• {r}" for r in reasons)
    )
    try:
        import app.digest as digest_mod

        token, chat_id = digest_mod.resolve_colleague_bot_credentials(conn)
        if token and chat_id and os.environ.get("DISABLE_BOT_ALERTS") != "1":
            digest_mod._post(
                digest_mod.SEND_URL.format(token=token),
                {"chat_id": str(chat_id), "text": alert_text},
                opener,
            )
            alert_triggered = True
        elif not token or not chat_id:
            alert_triggered = True
    except Exception as exc:
        logger.warning("Outreach SLO watchdog alert failed: %s", exc)
        alert_triggered = False

    if alert_triggered:
        _set_kv(conn, alert_kv_key, today_utc_str)
        _set_kv(
            conn,
            "outreach_slo_watchdog_last_event",
            json.dumps(
                {
                    "day": today_utc_str,
                    "reasons": reasons,
                    "created_at": eff_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                ensure_ascii=False,
            ),
        )
        conn.commit()

    return {
        "ok": False,
        "alert_triggered": alert_triggered,
        "reasons": reasons,
        "sent_today_total": sent_today_total,
        "running_pending": running_pending_count,
        "healthy_accounts": healthy_tg,
        "connected_accounts": connected_tg,
        "elapsed_window_minutes": elapsed_minutes,
    }



def _validate_campaign_steps_for_preview(camp: dict) -> tuple[list[dict], list[dict]]:
    violations: list[dict] = []
    if _has_legacy_creatoros_brand(camp.get("name")) or _has_legacy_creatoros_brand(
        camp.get("custom_step_templates_json")
    ):
        violations.append(
            {
                "code": "legacy_brand_creatoros",
                "message": "Название кампании или шаблоны содержат устаревший бренд CreatorOS",
            }
        )
    steps = camp.get("steps") or []
    if not steps:
        violations.append(
            {
                "code": "followup_before_step1",
                "message": "У кампании отсутствуют шаги рассылки (требуется Step 1)",
            }
        )
        return steps, violations

    expected_orders = list(range(1, len(steps) + 1))
    actual_orders = [int(s.get("step_order") or 0) for s in steps]
    if actual_orders != expected_orders:
        violations.append(
            {
                "code": "followup_before_step1",
                "message": (
                    f"Нарушен порядок шагов: ожидалось {expected_orders}, "
                    f"получено {actual_orders} (Step 1 должен идти до follow-up)"
                ),
            }
        )

    camp_lang = str(camp.get("language") or "").strip().lower()
    if camp_lang in ("ru", "en", "ar"):
        custom_dict = _parse_custom_step_templates_safe(camp.get("custom_step_templates_json"))
        for key_lbl, tmpl_txt in _iter_custom_template_step_texts(custom_dict):
            lang_err = _validate_template_text_language(
                tmpl_txt, camp_lang, label=f"custom_step_templates.{key_lbl}"
            )
            if lang_err:
                violations.append(
                    {
                        "code": "language_mismatch",
                        "message": lang_err,
                    }
                )

    for step in steps:
        order_val = int(step.get("step_order") or 0)
        tmpl = str(step.get("template_text") or "")
        if _has_legacy_creatoros_brand(tmpl):
            violations.append(
                {
                    "code": "legacy_brand_creatoros",
                    "message": f"Шаг {order_val} содержит устаревший бренд CreatorOS",
                }
            )
        if order_val == 1 and _is_followup_step1_violation(tmpl):
            violations.append(
                {
                    "code": "followup_before_step1",
                    "message": "Step 1 содержит текст или токен follow-up (запрещено слать follow-up первым сообщением)",
                }
            )
        if camp_lang in ("ru", "en", "ar"):
            lang_err = _validate_template_text_language(
                tmpl, camp_lang, label=f"Step {order_val}"
            )
            if lang_err:
                violations.append(
                    {
                        "code": "language_mismatch",
                        "message": lang_err,
                    }
                )
    return steps, violations


def preview_outreach_batch(
    conn,
    campaign_id: int,
    *,
    sample_size: int = 5,
    max_send: int | None = None,
    respect_delays: bool = True,
    strict: bool = True,
) -> dict:
    """Dry-run validator (Rule 5): preview 3-5 fresh recipients and enforce SoftUGC + Step 1 invariants."""
    if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size < 1:
        raise ValueError("sample_size должен быть положительным целым числом")
    effective_sample = min(5, max(3, sample_size))

    camp = get_campaign(conn, campaign_id)
    steps, violations = _validate_campaign_steps_for_preview(camp)
    violations.extend(
        find_vacancy_account_pool_violations(conn, int(campaign_id), camp=camp)
    )
    step1 = steps[0] if steps else None
    preview_provider = "whatsapp" if is_whatsapp_campaign(camp) else "telegram"
    camp_lang = str(camp.get("language") or "").strip().lower()
    preview_lead_cols = _table_columns_set(conn, "leads")
    preview_extra_lead_sel = ""
    if "segment" in preview_lead_cols:
        preview_extra_lead_sel += ", l.segment AS lead_segment"
    if "language" in preview_lead_cols:
        preview_extra_lead_sel += ", l.language AS lead_language"
    if "pool_usd" in preview_lead_cols:
        preview_extra_lead_sel += ", l.pool_usd AS lead_pool_usd"
    if "company_domain" in preview_lead_cols:
        preview_extra_lead_sel += ", l.company_domain AS lead_company_domain"

    rows = conn.execute(
        f"""
        SELECT cr.*, l.niche AS lead_niche, l.created_at AS lead_created_at, l.status AS lead_status,
               l.note AS lead_note, l.description AS lead_description,
               l.url AS lead_url, l.lead_source AS lead_source{preview_extra_lead_sel}
        FROM campaign_recipients cr
        LEFT JOIN leads l ON l.id = cr.lead_id
        WHERE cr.campaign_id = ?
          AND cr.status IN ('pending', 'in_progress')
        ORDER BY CASE WHEN COALESCE(cr.current_step, 0) = 0 THEN 0 ELSE 1 END, cr.id
        """,
        (campaign_id,),
    ).fetchall()

    now_dt = datetime.now(timezone.utc)
    fresh_candidates: list[dict] = []
    legacy_skipped: list[int] = []
    previews: list[dict] = []
    valid_followup_count = 0
    is_qa_preview = _is_qa_campaign_name(camp.get("name"))
    is_vac_preview = is_vacancy_campaign(camp)
    is_ofm_preview = is_ofm_campaign(camp)
    from app.hygiene import _has_messenger_contact, sniper_lead_violation_reason

    for row in rows:
        rec = as_dict(row)
        step_idx = int(rec.get("current_step") or 0)
        clean_uname = _clean_handle(rec.get("username")) or ""
        raw_tg_id = rec.get("telegram_user_id")
        real_peer_id = (
            int(raw_tg_id)
            if raw_tg_id is not None and not _is_synthetic_peer_id(raw_tg_id)
            else None
        )
        clean_phone = str(rec.get("phone") or "").strip()
        rec_lead_id = int(rec["lead_id"]) if rec.get("lead_id") is not None else None

        rec_has_contact = _has_messenger_contact(
            username=clean_uname,
            phone=clean_phone,
            telegram_user_id=real_peer_id,
        )
        eff_preview_segment = str(
            camp.get("segment") or rec.get("lead_segment") or rec.get("segment") or ""
        ).strip().lower()
        rec_sniper_reason = (
            ""
            if is_qa_preview
            else (
                sniper_lead_violation_reason(
                    name=str(rec.get("name") or ""),
                    company=str(rec.get("company") or ""),
                    niche=str(rec.get("category") or rec.get("lead_niche") or ""),
                    note=f"{rec.get('their_angle') or ''}\n{rec.get('note') or ''}\n{rec.get('lead_note') or ''}".strip(),
                    description=str(rec.get("lead_description") or ""),
                    url=str(rec.get("website") or rec.get("lead_url") or ""),
                    lead_source=str(rec.get("lead_source") or ""),
                    vacancies_enabled=is_vac_preview,
                    ofm_enabled=is_ofm_preview,
                    segment=eff_preview_segment,
                )
                or _whale_icp_guard_reason(rec, camp)
            )
        )

        camp_prof_all = str(camp.get("copy_profile") or "").strip().lower()
        if camp_prof_all in ("softugc_v3", "softugc_v3_ru") and not is_qa_preview:
            from leadgen.softugc_v3_copy import has_v3_legacy_or_tag_violation

            for fu_order, fu_col in ((2, "step2_text"), (3, "step3_text")):
                if step_idx <= fu_order - 1:
                    fu_val = str(rec.get(fu_col) or "").strip()
                    if fu_val:
                        bad_fu, bad_fu_reason = has_v3_legacy_or_tag_violation(
                            fu_val, step_order=fu_order, lead_name=str(rec.get("name") or "")
                        )
                        if bad_fu:
                            violations.append(
                                {
                                    "code": "legacy_v2_or_tag_leak_in_v3",
                                    "recipient_id": int(rec["id"]),
                                    "message": (
                                        f"В v3-кампании для получателя #{rec['id']} Step {fu_order} "
                                        f"содержит старый v2-копирайт или @тег: {bad_fu_reason}"
                                    ),
                                }
                            )

        if step_idx >= 1 or rec.get("status") == "in_progress":
            has_followup_defect = False
            if not is_qa_preview and not rec_has_contact:
                has_followup_defect = True
                violations.append(
                    {
                        "code": "contactless_recipient",
                        "recipient_id": int(rec["id"]),
                        "message": f"У получателя #{rec['id']} отсутствуют контакты (username/phone/telegram_user_id)",
                    }
                )
            if rec_sniper_reason:
                has_followup_defect = True
                violations.append(
                    {
                        "code": "sniper_icp_violation",
                        "recipient_id": int(rec["id"]),
                        "message": f"Получатель #{rec['id']} отклонён Sniper ICP-фильтром: {rec_sniper_reason}",
                    }
                )
            prior_acc = _lookup_prior_outgoing_account(
                conn,
                clean_uname=clean_uname.lower(),
                real_peer_id=real_peer_id,
                clean_phone=clean_phone,
                lead_id_val=rec_lead_id,
            )
            if prior_acc is None and not rec.get("last_sent_at"):
                violations.append(
                    {
                        "code": "followup_before_step1",
                        "recipient_id": int(rec["id"]),
                        "message": f"Получатель #{rec['id']} стоит на follow-up без отправленного Step 1",
                    }
                )
            elif not has_followup_defect:
                valid_followup_count += 1
            continue

        if is_legacy_exhausted_recipient(rec, step_idx=0, campaign_name=camp.get("name")):
            legacy_skipped.append(int(rec["id"]))
            continue

        step1_ctx = (
            _attach_campaign_meta_to_step(step1, camp, provider=preview_provider)
            if step1 is not None
            else None
        )
        rendered_text = (
            _render_step_text(step1_ctx, 0, rec, campaign_name=camp.get("name"))
            if step1_ctx is not None
            else ""
        )
        step1_image_url = (
            resolve_step_image_url(step1_ctx, 0, camp=camp, provider=preview_provider)
            if step1_ctx is not None
            else None
        )
        row_violations: list[str] = []
        if not is_qa_preview and not rec_has_contact:
            row_violations.append("contactless_recipient")
            violations.append(
                {
                    "code": "contactless_recipient",
                    "recipient_id": int(rec["id"]),
                    "message": f"У получателя #{rec['id']} отсутствуют контакты (username/phone/telegram_user_id)",
                }
            )
        if rec_sniper_reason:
            row_violations.append("sniper_icp_violation")
            violations.append(
                {
                    "code": "sniper_icp_violation",
                    "recipient_id": int(rec["id"]),
                    "message": f"Получатель #{rec['id']} отклонён Sniper ICP-фильтром: {rec_sniper_reason}",
                }
            )
        camp_prof_preview = str(camp.get("copy_profile") or "").strip().lower()
        if camp_prof_preview in ("softugc_v3", "softugc_v3_ru") and not is_qa_preview:
            from leadgen.softugc_v3_copy import has_v3_legacy_or_tag_violation

            raw_db_s1 = str(rec.get("step1_text") or "").strip()
            bad_raw_v3, bad_raw_reason = (
                has_v3_legacy_or_tag_violation(raw_db_s1, step_order=1)
                if raw_db_s1
                else (False, "")
            )
            bad_ren_v3, bad_ren_reason = has_v3_legacy_or_tag_violation(
                rendered_text, step_order=1
            )
            if bad_raw_v3 or bad_ren_v3:
                row_violations.append("legacy_v2_or_tag_leak_in_v3")
                violations.append(
                    {
                        "code": "legacy_v2_or_tag_leak_in_v3",
                        "recipient_id": int(rec["id"]),
                        "message": (
                            f"В v3-кампании для получателя #{rec['id']} обнаружен старый v2-копирайт или @тег: "
                            f"{bad_raw_reason or bad_ren_reason}"
                        ),
                    }
                )
        if _has_legacy_creatoros_brand(rendered_text):
            row_violations.append("legacy_brand_creatoros")
            violations.append(
                {
                    "code": "legacy_brand_creatoros",
                    "recipient_id": int(rec["id"]),
                    "message": f"В тексте для получателя #{rec['id']} обнаружен устаревший бренд CreatorOS",
                }
            )
        if _is_followup_step1_violation(rendered_text):
            row_violations.append("followup_before_step1")
            violations.append(
                {
                    "code": "followup_before_step1",
                    "recipient_id": int(rec["id"]),
                    "message": f"Текст Step 1 для получателя #{rec['id']} содержит формулировку follow-up",
                }
            )
        if not rendered_text.strip():
            row_violations.append("empty_step1_message")
            violations.append(
                {
                    "code": "empty_step1_message",
                    "recipient_id": int(rec["id"]),
                    "message": f"Пустое сообщение Step 1 для получателя #{rec['id']}",
                }
            )
        elif camp_lang in ("ru", "en", "ar"):
            lang_ok, lang_reason = _validate_recipient_copy_language(rendered_text, camp_lang, rec)
            if not lang_ok:
                row_violations.append("language_mismatch")
                violations.append(
                    {
                        "code": "language_mismatch",
                        "recipient_id": int(rec["id"]),
                        "message": f"Несоответствие языка кампании ({camp_lang}) у получателя #{rec['id']}: {lang_reason}",
                    }
                )

        created_dt, earliest_raw = _earliest_recipient_dt(rec)
        created_raw = earliest_raw or rec.get("lead_created_at") or rec.get("created_at")
        age_hours = (
            round(max(0.0, (now_dt - created_dt).total_seconds() / 3600.0), 2)
            if created_dt is not None
            else None
        )
        if is_vacancy_campaign(camp) and not _is_qa_campaign_name(
            camp.get("name")
        ):
            vac_preview_blob = " ".join(
                str(x or "")
                for x in (
                    rec.get("name"),
                    rec.get("company"),
                    rec.get("their_angle"),
                    rec.get("note"),
                    rendered_text,
                )
            )
            if _VACANCY_JUNK_ROLE_RE.search(vac_preview_blob):
                row_violations.append("vacancy_junk_role")
                violations.append(
                    {
                        "code": "vacancy_junk_role",
                        "recipient_id": int(rec["id"]),
                        "message": f"Нерелевантная мелкая вакансия (сторисмейкер/мемы/иллюстрации) у получателя #{rec['id']}",
                    }
                )
            if (
                age_hours is not None
                and age_hours > VACANCY_MAX_STEP1_AGE_HOURS
            ):
                row_violations.append("stale_vacancy_lead")
                violations.append(
                    {
                        "code": "stale_vacancy_lead",
                        "recipient_id": int(rec["id"]),
                        "message": f"Устаревшая вакансия ({age_hours:.1f}ч > {VACANCY_MAX_STEP1_AGE_HOURS:.0f}ч) у получателя #{rec['id']}",
                    }
                )
        candidate_info = {
            "recipient_id": int(rec["id"]),
            "lead_id": rec_lead_id,
            "username": clean_uname or rec.get("username"),
            "name": rec.get("name") or "",
            "company": rec.get("company") or "",
            "status": rec.get("status"),
            "lead_status": rec.get("lead_status"),
            "current_step": step_idx,
            "step_order": int(step1.get("step_order") or 1) if step1 else 1,
            "created_at": created_raw,
            "lead_age_hours": age_hours,
            "untouched": True,
            "brand": "SoftUGC",
            "message_text": rendered_text,
            "image_url": step1_image_url,
            "forbidden_patterns": row_violations,
        }
        fresh_candidates.append(candidate_info)
        if len(previews) < effective_sample:
            previews.append(candidate_info)

    if not fresh_candidates:
        if legacy_skipped:
            violations.append(
                {
                    "code": "legacy_1300_base_only",
                    "message": "В выборке только отработанные лиды старой базы 1300+; свежих нетронутых лидов нет",
                }
            )
        elif valid_followup_count == 0 and not any(
            v.get("code") == "followup_before_step1" for v in violations
        ):
            violations.append(
                {
                    "code": "no_fresh_untouched_leads",
                    "message": "Нет свежих нетронутых лидов для рассылки",
                }
            )

    deduped_violations: list[dict] = []
    seen_viol: set[tuple[str, str]] = set()
    for v in violations:
        key = (str(v.get("code") or ""), str(v.get("message") or ""))
        if key not in seen_viol:
            seen_viol.add(key)
            deduped_violations.append(v)

    result = {
        "ok": len(deduped_violations) == 0,
        "dry_run": True,
        "campaign_id": int(camp["id"]),
        "campaign_name": camp["name"],
        "brand": "SoftUGC",
        "max_send": max_send,
        "respect_delays": bool(respect_delays),
        "total_candidates_checked": len(rows),
        "fresh_untouched_count": len(fresh_candidates),
        "skipped_legacy_count": len(legacy_skipped),
        "sample_count": len(previews),
        "previews": previews,
        "forbidden_pattern_count": len(deduped_violations),
        "violations": deduped_violations,
        "sent": 0,
    }
    if strict and deduped_violations:
        raise ValueError("; ".join(v["message"] for v in deduped_violations))
    return result


_STOP_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_GENERIC_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "icloud.com",
        "me.com",
        "mail.ru",
        "yandex.ru",
        "ya.ru",
        "bk.ru",
        "inbox.ru",
        "list.ru",
        "proton.me",
        "protonmail.com",
        "aol.com",
    }
)
_NON_COMPANY_STOP_HOSTS: frozenset[str] = frozenset(
    {
        "t.me",
        "telegram.me",
        "linkedin.com",
        "x.com",
        "twitter.com",
        "instagram.com",
        "youtube.com",
        "youtu.be",
        "facebook.com",
        "tiktok.com",
        "github.com",
        "substack.com",
        "medium.com",
        "notion.site",
        "linktr.ee",
        "carrd.co",
        "shopify.com",
        "myshopify.com",
        "apps.apple.com",
        "play.google.com",
        "producthunt.com",
        "whop.com",
        "gumroad.com",
        "discord.gg",
    }
)
_STOP_LINKEDIN_RE = re.compile(
    r"(?:https?://)?(?:[A-Za-z0-9-]+\.)?linkedin\.com/(in|company)/([A-Za-z0-9_%\-]+)",
    re.IGNORECASE,
)


def _normalize_stop_domain(
    raw_domain: Any = None,
    raw_email: Any = None,
    raw_url: Any = None,
) -> str:
    """Return normalized corporate domain (excluding free webmail & social hosts)."""
    candidates: list[str] = []
    if raw_domain:
        candidates.append(str(raw_domain).strip())
    norm_email = _normalize_stop_email(raw_email)
    if norm_email and "@" in norm_email:
        candidates.append(norm_email.split("@", 1)[1].strip())
    if raw_url:
        candidates.append(str(raw_url).strip())

    for cand in candidates:
        if "@" in cand and "://" not in cand:
            cand = cand.rsplit("@", 1)[1].strip()
        dom = _normalize_company_domain_key(cand)
        if not dom or "." not in dom:
            continue
        if dom in _GENERIC_EMAIL_DOMAINS or dom in _NON_COMPANY_STOP_HOSTS:
            continue
        if any(dom.endswith(f".{host}") for host in _NON_COMPANY_STOP_HOSTS):
            continue
        return dom
    return ""


def _normalize_stop_linkedin_url(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _STOP_LINKEDIN_RE.search(s)
    if not m:
        return ""
    return f"linkedin.com/{m.group(1).lower()}/{m.group(2).rstrip('/').lower()}"


def _ensure_global_channel_stops_table(conn: sqlite3.Connection) -> None:
    """Create `global_channel_stops` and lead events table idempotently in SQLite."""
    from app.events import ensure_events_table

    ensure_events_table(conn)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS global_channel_stops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
            email TEXT,
            username TEXT,
            phone TEXT,
            x_handle TEXT,
            company_domain TEXT,
            linkedin_url TEXT,
            source_channel TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    _ensure_column(conn, "global_channel_stops", "company_domain", "TEXT")
    _ensure_column(conn, "global_channel_stops", "linkedin_url", "TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_global_stops_lead ON global_channel_stops(lead_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_global_stops_email ON global_channel_stops(lower(email))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_global_stops_x ON global_channel_stops(lower(x_handle))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_global_stops_domain ON global_channel_stops(lower(company_domain))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_global_stops_linkedin ON global_channel_stops(lower(linkedin_url))")


def _normalize_stop_email(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s.startswith("mailto:"):
        s = s[7:].strip()
    return s if s and _STOP_EMAIL_RE.match(s) else ""


def _normalize_stop_x_handle(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.search(r"(?:https?://)?(?:www\.)?(?:x\.com|twitter\.com)/@?([A-Za-z0-9_]{1,15})\b", s, re.I)
    if m:
        return m.group(1).lower()
    clean = s.lstrip("@").strip()
    return clean.lower() if re.fullmatch(r"[A-Za-z0-9_]{1,15}", clean) else ""


def global_stop_all_channels_for_lead(
    conn: sqlite3.Connection,
    lead_id: int,
    *,
    reason: str,
    source_channel: str = "telegram",
    extra_meta: Mapping[str, Any] | None = None,
    min_sent_at: str | None = None,
    clear_snooze: bool = True,
    include_company_siblings: bool = True,
) -> dict[str, Any]:
    """Stop ALL pending/in_progress outreach across SQLite queues for `lead_id` and log lead_events."""
    from app.events import record_lead_event

    lid = int(lead_id)
    clean_reason = str(reason or "global_stop").strip() or "global_stop"
    clean_channel = str(source_channel or "telegram").strip().lower() or "telegram"
    now = utc_now()
    min_sent_norm = _norm_ts(min_sent_at) if min_sent_at else ""

    _ensure_global_channel_stops_table(conn)

    lead_row = (
        conn.execute("SELECT * FROM leads WHERE id = ? LIMIT 1", (lid,)).fetchone()
        if _table_exists_outreach(conn, "leads")
        else None
    )
    lead_email = _normalize_stop_email(lead_row["email"]) if lead_row is not None and "email" in lead_row.keys() else ""
    lead_phone = str(lead_row["phone"] or "").strip() if lead_row is not None and "phone" in lead_row.keys() else ""
    lead_phone_digits = re.sub(r"\D", "", lead_phone)[-15:] if lead_phone else ""
    lead_user = (
        clean_tg_username_lookup(lead_row["username"])
        if lead_row is not None and "username" in lead_row.keys() and lead_row["username"]
        else ""
    )
    lead_tg_uid = lead_row["telegram_user_id"] if lead_row is not None and "telegram_user_id" in lead_row.keys() else None
    lead_domain = (
        _normalize_stop_domain(
            lead_row["company_domain"] if "company_domain" in lead_row.keys() else None,
            lead_email,
            lead_row["url"] if "url" in lead_row.keys() else None,
        )
        if lead_row is not None
        else ""
    )
    lead_linkedin = ""
    if lead_row is not None:
        for col in ("linkedin_url", "manual_action_url", "url", "secondary_contact_json"):
            if col in lead_row.keys() and lead_row[col]:
                found_li = _normalize_stop_linkedin_url(lead_row[col])
                if found_li:
                    lead_linkedin = found_li
                    break
    lead_x_handle = ""
    if lead_row is not None:
        for col in ("manual_action_url", "url", "secondary_contact_json"):
            if col in lead_row.keys() and lead_row[col]:
                found_x = _normalize_stop_x_handle(lead_row[col])
                if found_x:
                    lead_x_handle = found_x
                    break

    sibling_lead_ids: set[int] = set()
    if include_company_siblings and _table_exists_outreach(conn, "leads") and (lead_domain or lead_linkedin):
        lcols_all = _table_columns_set(conn, "leads")
        sel_cols = ["id", "email", "url"]
        if "company_domain" in lcols_all:
            sel_cols.append("company_domain")
        if "manual_action_url" in lcols_all:
            sel_cols.append("manual_action_url")
        if "linkedin_url" in lcols_all:
            sel_cols.append("linkedin_url")
        sib_clauses: list[str] = []
        sib_params: list[Any] = [lid]
        if lead_domain:
            if "company_domain" in lcols_all:
                sib_clauses.append("lower(COALESCE(company_domain, '')) LIKE ?")
                sib_params.append(f"%{lead_domain}%")
            sib_clauses.append("lower(COALESCE(url, '')) LIKE ?")
            sib_params.append(f"%{lead_domain}%")
            sib_clauses.append("lower(COALESCE(email, '')) LIKE ?")
            sib_params.append(f"%@{lead_domain}")
        if lead_linkedin:
            if "linkedin_url" in lcols_all:
                sib_clauses.append("lower(COALESCE(linkedin_url, '')) LIKE ?")
                sib_params.append(f"%{lead_linkedin}%")
            if "manual_action_url" in lcols_all:
                sib_clauses.append("lower(COALESCE(manual_action_url, '')) LIKE ?")
                sib_params.append(f"%{lead_linkedin}%")
            sib_clauses.append("lower(COALESCE(url, '')) LIKE ?")
            sib_params.append(f"%{lead_linkedin}%")
        if sib_clauses:
            cand_rows = conn.execute(
                f"SELECT {', '.join(sel_cols)} FROM leads WHERE id != ? AND ({' OR '.join(sib_clauses)})",
                sib_params,
            ).fetchall()
            for crow in cand_rows:
                cd = as_dict(crow)
                matched_sib = False
                if lead_domain:
                    c_dom = _normalize_stop_domain(cd.get("company_domain"), cd.get("email"), cd.get("url"))
                    if c_dom == lead_domain:
                        matched_sib = True
                if not matched_sib and lead_linkedin:
                    c_li = _normalize_stop_linkedin_url(
                        cd.get("linkedin_url") or cd.get("manual_action_url") or cd.get("url")
                    )
                    if c_li == lead_linkedin:
                        matched_sib = True
                if matched_sib:
                    sibling_lead_ids.add(int(cd["id"]))

    reason_low = clean_reason.lower()
    is_reply = "reply" in reason_low or "replied" in reason_low
    is_unsub = any(tok in reason_low for tok in ("unsub", "dnc", "opt_out", "opt-out"))
    target_rec_status = "replied" if is_reply else "failed"
    stop_error_text = None if is_reply else f"global_stop:{clean_channel}:{clean_reason}"

    stopped_recipients = 0
    stopped_campaign_ids: set[int] = set()
    stopped_channels: set[str] = set()

    if _table_exists_outreach(conn, "campaign_recipients"):
        rec_clauses = ["cr.lead_id = ?"]
        rec_params: list[Any] = [lid]
        if sibling_lead_ids:
            ph_sib = ",".join("?" for _ in sibling_lead_ids)
            rec_clauses.append(f"cr.lead_id IN ({ph_sib})")
            rec_params.extend(sorted(sibling_lead_ids))
        if lead_tg_uid is not None:
            rec_clauses.append("cr.telegram_user_id = ?")
            rec_params.append(int(lead_tg_uid))
        if lead_user:
            rec_clauses.append(f"(cr.username IS NOT NULL AND {sql_norm_tg_username_expr('cr.username')} = ?)")
            rec_params.append(lead_user)
        if lead_phone:
            digits = re.sub(r"\D", "", lead_phone)[-15:]
            variants = {lead_phone}
            if len(digits) >= 7:
                variants.update({digits, f"+{digits}"})
            ph = ",".join("?" for _ in variants)
            rec_clauses.append(f"(cr.phone IS NOT NULL AND cr.phone IN ({ph}))")
            rec_params.extend(sorted(variants))
        if include_company_siblings and lead_domain:
            rec_clauses.append("(cr.website IS NOT NULL AND lower(cr.website) LIKE ?)")
            rec_params.append(f"%{lead_domain}%")

        rows = conn.execute(
            f"""
            SELECT cr.id, cr.lead_id, cr.campaign_id, cr.status, cr.last_sent_at, cr.website,
                   cr.telegram_user_id, cr.username, cr.phone,
                   COALESCE(a.provider, 'telegram') AS provider
            FROM campaign_recipients cr
            LEFT JOIN accounts a ON a.id = COALESCE(cr.sent_account_id, cr.assigned_account_id)
            WHERE ({' OR '.join(rec_clauses)})
              AND cr.status IN ('pending', 'in_progress')
            """,
            rec_params,
        ).fetchall()
        for rr in rows:
            if min_sent_norm and str(rr["status"] or "").strip().lower() == "in_progress":
                rec_sent_norm = _norm_ts(rr["last_sent_at"])
                if rec_sent_norm and rec_sent_norm > min_sent_norm:
                    continue
            rr_lid = int(rr["lead_id"]) if rr["lead_id"] is not None else None
            rr_phone_digits = re.sub(r"\D", "", str(rr["phone"] or ""))[-15:] if rr["phone"] else ""
            is_primary_match = (
                rr_lid == lid
                or (lead_tg_uid is not None and rr["telegram_user_id"] is not None and int(rr["telegram_user_id"]) == int(lead_tg_uid))
                or (lead_user and rr["username"] and clean_tg_username_lookup(rr["username"]) == lead_user)
                or (len(lead_phone_digits) >= 7 and rr_phone_digits == lead_phone_digits)
            )
            if not is_primary_match and rr_lid not in sibling_lead_ids:
                if not (include_company_siblings and lead_domain and _normalize_stop_domain(None, None, rr["website"]) == lead_domain):
                    continue
            row_status = target_rec_status if is_primary_match else "failed"
            row_err = stop_error_text if is_primary_match else f"global_stop:{clean_channel}:{clean_reason}:company_domain"
            conn.execute(
                """
                UPDATE campaign_recipients
                SET status = ?, error_text = COALESCE(?, error_text), updated_at = ?
                WHERE id = ?
                """,
                (row_status, row_err, now, int(rr["id"])),
            )
            stopped_recipients += 1
            if rr["campaign_id"] is not None:
                stopped_campaign_ids.add(int(rr["campaign_id"]))
            stopped_channels.add(str(rr["provider"] or "telegram").strip().lower())

    stopped_email_rows = 0
    all_stop_lead_ids = sorted({lid, *sibling_lead_ids})
    if _table_exists_outreach(conn, "warmbly_dispatches"):
        warmbly_status = "replied" if is_reply else "unsubscribed" if is_unsub else "stopped"
        ph_all = ",".join("?" for _ in all_stop_lead_ids)
        w_clauses = [f"lead_id IN ({ph_all})"]
        w_params: list[Any] = list(all_stop_lead_ids)
        if lead_email:
            w_clauses.append("lower(email) = ?")
            w_params.append(lead_email)
        cur_w = conn.execute(
            f"""
            UPDATE warmbly_dispatches
            SET status = ?, error_text = ?, updated_at = ?
            WHERE ({' OR '.join(w_clauses)}) AND status = 'enqueued'
            """,
            (warmbly_status, f"{clean_channel}:{clean_reason}", now, *w_params),
        )
        stopped_email_rows = int(cur_w.rowcount or 0)
        if stopped_email_rows > 0:
            stopped_channels.add("email")

    stopped_x_rows = 0
    if _table_exists_outreach(conn, "x_dm_dispatches"):
        ph_all = ",".join("?" for _ in all_stop_lead_ids)
        x_clauses = [f"lead_id IN ({ph_all})"]
        x_params: list[Any] = list(all_stop_lead_ids)
        if lead_x_handle:
            x_clauses.append("lower(x_handle) = ?")
            x_params.append(lead_x_handle)
        cur_x = conn.execute(
            f"""
            UPDATE x_dm_dispatches
            SET status = 'stopped', error_text = ?, updated_at = ?
            WHERE ({' OR '.join(x_clauses)}) AND status IN ('pending', 'queued')
            """,
            (f"global_stop:{clean_channel}:{clean_reason}", now, *x_params),
        )
        stopped_x_rows = int(cur_x.rowcount or 0)
        if stopped_x_rows > 0:
            stopped_channels.add("x_dm")

    stopped_trojan_rows = 0
    if _table_exists_outreach(conn, "trojan_demo_queue"):
        ph_all = ",".join("?" for _ in all_stop_lead_ids)
        cur_t = conn.execute(
            f"""
            UPDATE trojan_demo_queue
            SET status = 'stopped', decision_note = ?, decided_at = ?, updated_at = ?
            WHERE lead_id IN ({ph_all}) AND status = 'pending'
            """,
            (f"global_stop:{clean_channel}:{clean_reason}", now, now, *all_stop_lead_ids),
        )
        stopped_trojan_rows = int(cur_t.rowcount or 0)
        if stopped_trojan_rows > 0:
            stopped_channels.add("trojan_demo")

    existing_gcs = (
        conn.execute(
            """
            SELECT id FROM global_channel_stops
            WHERE lead_id = ? AND lower(source_channel) = ? AND lower(reason) = ?
            LIMIT 1
            """,
            (lid, clean_channel, clean_reason.lower()),
        ).fetchone()
        if lead_row is not None
        else None
    )
    if existing_gcs is None:
        conn.execute(
            """
            INSERT INTO global_channel_stops (
                lead_id, email, username, phone, x_handle, company_domain, linkedin_url,
                source_channel, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                lid if lead_row is not None else None,
                lead_email or None,
                lead_user or None,
                lead_phone or None,
                lead_x_handle or None,
                (lead_domain or None) if include_company_siblings else None,
                (lead_linkedin or None) if include_company_siblings else None,
                clean_channel,
                clean_reason,
                now,
            ),
        )

    if lead_row is not None:
        from app.db import UNQUALIFIED_STATUS_ALIASES
        from app.digest import is_closed_lead_status

        prev_status = str(lead_row["status"] or "").strip().lower()
        prev_at = (
            str(lead_row["airtable_status"] or "").strip().lower()
            if "airtable_status" in lead_row.keys()
            else ""
        )
        if is_reply and not is_closed_lead_status(prev_status, prev_at):
            if clear_snooze:
                conn.execute(
                    """
                    UPDATE leads
                    SET status = CASE WHEN status IN ('new', 'waiting') THEN 'talking' ELSE status END,
                        snooze_until = CASE WHEN COALESCE(snooze_cancel_on_reply, 1) = 1 THEN NULL ELSE snooze_until END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, lid),
                )
            else:
                conn.execute(
                    """
                    UPDATE leads
                    SET status = CASE WHEN status IN ('new', 'waiting') THEN 'talking' ELSE status END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, lid),
                )
        elif is_unsub and not is_closed_lead_status(prev_status, prev_at, won_only=True) and (
            prev_status not in UNQUALIFIED_STATUS_ALIASES
            and prev_at not in UNQUALIFIED_STATUS_ALIASES
        ):
            conn.execute(
                """
                UPDATE leads
                SET status = 'lost', airtable_status = 'Cancelled', next_step = ?, updated_at = ?
                WHERE id = ?
                """,
                (f"DNC ({clean_channel}: {clean_reason})", now, lid),
            )

    event_meta: dict[str, Any] = {
        "source_channel": clean_channel,
        "reason": clean_reason,
        "company_domain": lead_domain or None,
        "linkedin_url": lead_linkedin or None,
        "stopped_company_lead_ids": sorted(sibling_lead_ids),
        "stopped_recipients": stopped_recipients,
        "stopped_campaign_ids": sorted(stopped_campaign_ids),
        "stopped_email_rows": stopped_email_rows,
        "stopped_x_rows": stopped_x_rows,
        "stopped_trojan_rows": stopped_trojan_rows,
        "stopped_channels": sorted(stopped_channels),
    }
    if extra_meta:
        event_meta.update(dict(extra_meta))

    event_row = record_lead_event(
        conn,
        lid,
        "global_reply_stop",
        f"Глобальный стоп всех каналов ({clean_channel}: {clean_reason})",
        event_meta,
        created_at=now,
        commit=False,
    )
    conn.commit()

    return {
        "ok": True,
        "lead_id": lid,
        "lead_found": lead_row is not None,
        "reason": clean_reason,
        "source_channel": clean_channel,
        "company_domain": lead_domain or None,
        "linkedin_url": lead_linkedin or None,
        "stopped_company_lead_ids": sorted(sibling_lead_ids),
        "stopped_recipients": stopped_recipients,
        "stopped_campaign_ids": sorted(stopped_campaign_ids),
        "stopped_email_rows": stopped_email_rows,
        "stopped_x_rows": stopped_x_rows,
        "stopped_trojan_rows": stopped_trojan_rows,
        "stopped_channels": sorted(stopped_channels),
        "event_id": int(event_row["id"]) if event_row and event_row.get("id") is not None else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Outreach batch CLI (Rule 5 dry-run supported)")
    parser.add_argument("--db", default=os.environ.get("CRMTG_DB", str(DEFAULT_DB)), help="Path to SQLite DB")
    parser.add_argument("--campaign-id", type=int, required=True, help="Campaign ID")
    parser.add_argument("--dry-run", action="store_true", help="Run mandatory Rule 5 dry-run preview and validation")
    parser.add_argument("--sample-size", type=int, default=5, help="Preview sample size (3-5)")
    parser.add_argument("--max-send", type=int, default=None, help="Optional max_send metadata")
    parser.add_argument("--respect-delays", action="store_true", help="Respect step delays")
    args = parser.parse_args(argv)

    if not args.dry_run:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "CLI requires --dry-run (Rule 5: mandatory dry-run before outreach).",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    from app.db import connect, init_db

    conn = connect(args.db)
    init_db(conn)
    try:
        res = preview_outreach_batch(
            conn,
            args.campaign_id,
            sample_size=args.sample_size,
            max_send=args.max_send,
            respect_delays=bool(args.respect_delays),
            strict=False,
        )
    finally:
        conn.close()

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
