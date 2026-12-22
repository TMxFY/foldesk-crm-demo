"""Wave C Telegram outreach hygiene, SIM geo-routing, $0 Stars policy, unread-drop detector, A2A warmup & atomic failover."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import sqlite3
import statistics
import sys
import time
from typing import Any, TypeVar
import uuid

from app.db import (
    UNQUALIFIED_STATUS_ALIASES,
    _is_sqlite_busy_snapshot,
    as_dict,
    locked_conn,
    utc_now,
    utc_today,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def _is_retryable_wal_error(exc: sqlite3.OperationalError) -> bool:
    if _is_sqlite_busy_snapshot(exc):
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def run_wal_immediate(
    conn: sqlite3.Connection,
    fn: Callable[[], _T],
    *,
    max_attempts: int = 6,
) -> _T:
    """Execute ``fn`` inside a WAL-safe ``BEGIN IMMEDIATE`` transaction with BUSY_SNAPSHOT retry.

    Acquires SQLite's write reservation before the first read (preventing DEFERRED->write
    ``SQLITE_BUSY_SNAPSHOT`` failures and read-then-write TOCTOU races). Falls back to a
    unique nested ``SAVEPOINT`` only when called inside an already-open caller transaction.
    """
    attempts = max(1, int(max_attempts))
    with locked_conn(conn):
        nested = bool(conn.in_transaction)
        if nested:
            if hasattr(conn, "transaction"):
                with conn.transaction():
                    return fn()
            sp_name = f"sp_{uuid.uuid4().hex[:12]}"
            conn.execute(f"SAVEPOINT {sp_name}")
            try:
                res = fn()
            except BaseException:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                raise
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            return res

        for attempt in range(attempts):
            try:
                if hasattr(conn, "transaction"):
                    with conn.transaction():
                        return fn()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    res = fn()
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                if conn.in_transaction:
                    conn.commit()
                return res
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                if attempt >= attempts - 1 or not _is_retryable_wal_error(exc):
                    raise
                time.sleep(0.02 * (attempt + 1))
                continue

        raise RuntimeError("WAL immediate transaction retry loop exhausted")

# Telegram system/service IDs that must never receive outreach DMs.
_SERVICE_PEER_IDS = frozenset((777000, 178220800, 1271266957, 93372553))

# Longest-prefix country/region mapping for SIM geo-classification.
_SIM_GEO_PREFIXES: tuple[tuple[str, str], ...] = (
    # Fragment anonymous numbers
    ("888", "FRAGMENT"),
    # Uzbekistan
    ("998", "UZ"),
    # Georgia (non-CIS, allowed for EN / GCC campaigns)
    ("995", "GE"),
    # CIS (+375 Belarus, +7 Russia/Kazakhstan)
    ("375", "CIS"),
    # MENA / GCC
    ("971", "MENA"),
    ("966", "MENA"),
    ("974", "MENA"),
    ("965", "MENA"),
    ("973", "MENA"),
    ("968", "MENA"),
    ("962", "MENA"),
    ("961", "MENA"),
    # Europe (3-digit prefixes first)
    ("381", "EU"),
    ("382", "EU"),
    ("385", "EU"),
    ("386", "EU"),
    ("387", "EU"),
    ("389", "EU"),
    ("351", "EU"),
    ("352", "EU"),
    ("353", "EU"),
    ("354", "EU"),
    ("355", "EU"),
    ("356", "EU"),
    ("357", "EU"),
    ("358", "EU"),
    ("359", "EU"),
    ("370", "EU"),
    ("371", "EU"),
    ("372", "EU"),
    ("377", "EU"),
    ("420", "EU"),
    ("421", "EU"),
    # Turkey
    ("90", "TR"),
    # MENA (2-digit)
    ("20", "MENA"),
    # Europe (2-digit)
    ("44", "EU"),
    ("49", "EU"),
    ("33", "EU"),
    ("34", "EU"),
    ("31", "EU"),
    ("48", "EU"),
    ("39", "EU"),
    ("32", "EU"),
    ("43", "EU"),
    ("41", "EU"),
    ("46", "EU"),
    ("47", "EU"),
    ("45", "EU"),
    ("36", "EU"),
    ("40", "EU"),
    ("30", "EU"),
    # 1-digit prefixes last
    ("7", "CIS"),
    ("1", "US"),
)

_EN_GCC_CAMPAIGN_NAME_RE = re.compile(
    r"(?:\bwhales?\s+en\b|\bgcc\b|\bmena\b|\bdubai\b|\buae\b|\benglish\b)",
    re.IGNORECASE,
)

_NON_PRIVATE_TG_URL_RE = re.compile(
    r"(?:^|/)(?:joinchat/|\+[A-Za-z0-9_-]{6,}|c/\d+|s/[A-Za-z0-9_]+)",
    re.IGNORECASE,
)

_NON_PRIVATE_HANDLE_RE = re.compile(
    r"(?:official(?:community|channel|group|chat|news|announcements)?|"
    r"_(?:channel|community|group|chat|news|broadcast|announcements|megagroup|supergroup|updates))$",
    re.IGNORECASE,
)

_GUESSED_SOURCE_MARKERS = frozenset(
    {
        "guess",
        "guessed",
        "heuristic",
        "heuristic_guess",
        "inferred",
        "unverified",
        "unverified_guess",
        "synthetic",
        "domain_guess",
        "pattern_guess",
    }
)

_SPAMBOT_ERROR_MARKERS = (
    "spambot",
    "peerflood",
    "peer_flood",
    "too many requests",
    "limited until",
    "account was blocked for violations",
    "you can only send messages to mutual contacts",
    "frozen_method_invalid",
)

_POSITIVE_AI_INTENTS = frozenset(
    {"hot_positive", "pricing_question", "demo_request", "positive", "interested"}
)
_NEGATIVE_AI_INTENTS = frozenset({"not_interested", "noise", "dnc", "spam", "unsubscribe"})
_POSITIVE_LEAD_STATUSES = frozenset(
    {"talking", "waiting", "call_scheduled", "won", "qualified", "interested"}
)
_NEGATIVE_LEAD_STATUSES = (
    frozenset({"lost", "dnc", "rejected", "not_interested", "archived"})
    | UNQUALIFIED_STATUS_ALIASES
)
_NEGATIVE_REPLY_TEXT_RE = re.compile(
    r"(?:\bnot\s+interested\b|\bno\s+thanks\b|\bunsubscribe\b|\bstop\s+messaging\b|"
    r"\bwrong\s+person\b|\bleave\s+me\s+alone\b|\bdon'?t\s+contact\b|\bspam\b|"
    r"не\s+интересн|отпиш|не\s+пишите|мимо|не\s+актуальн)",
    re.IGNORECASE,
)


def _parse_iso_dt(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _now_dt_and_iso(now_iso: str | None = None) -> tuple[datetime, str]:
    eff_iso = (now_iso or "").strip() or utc_now()
    dt = _parse_iso_dt(eff_iso)
    if dt is None:
        dt = datetime.now(timezone.utc)
        eff_iso = dt.strftime("%Y-%m-%dT%H:%M:%S")
    return dt, eff_iso


def _as_bool_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r[1]) for r in rows}
    except sqlite3.OperationalError:
        return set()


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _is_spambot_text(text: str | None) -> bool:
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(marker in low for marker in _SPAMBOT_ERROR_MARKERS)


def classify_account_sim_geo(phone: str | None) -> str:
    """Classify an account SIM phone number into geo buckets for routing and health reporting."""
    raw = str(phone or "").strip()
    if not raw:
        return "OTHER"
    if raw.startswith("00"):
        raw = raw[2:]
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 4:
        return "OTHER"
    for prefix, bucket in _SIM_GEO_PREFIXES:
        if digits.startswith(prefix):
            return bucket
    return "OTHER"


def is_account_geo_allowed_for_campaign(
    account: Mapping[str, Any] | dict[str, Any] | None,
    campaign: Mapping[str, Any] | dict[str, Any] | None,
) -> tuple[bool, str]:
    """Allow CIS (+7/+375) SIM accounts by default unless the campaign opts into block_cis_sim_for_en."""
    if not isinstance(account, Mapping):
        return False, "missing_account"
    explicit_geo = str(account.get("sim_geo") or "").strip().upper()
    sim_geo = explicit_geo or classify_account_sim_geo(account.get("phone"))
    if sim_geo != "CIS":
        return True, f"geo_ok:{sim_geo}"

    camp = campaign if isinstance(campaign, Mapping) else {}
    extra = (
        _parse_json_obj(camp.get("extra_json"))
        or _parse_json_obj(camp.get("settings"))
        or _parse_json_obj(camp.get("custom_step_templates_json"))
    )
    if _as_bool_flag(camp.get("allow_cis_sim_for_en")) or _as_bool_flag(extra.get("allow_cis_sim_for_en")):
        return True, "cis_override_allowed"
    if not (
        _as_bool_flag(camp.get("block_cis_sim_for_en"))
        or _as_bool_flag(extra.get("block_cis_sim_for_en"))
    ):
        return True, "geo_ok:CIS"

    lang = str(camp.get("language") or "").strip().lower()
    name = str(camp.get("name") or "").strip()
    segment = str(camp.get("segment") or "").strip().lower()

    is_en_or_ar = (
        lang in ("en", "ar")
        or lang.startswith(("en-", "en_", "ar-", "ar_"))
    )
    is_en_gcc_name = bool(_EN_GCC_CAMPAIGN_NAME_RE.search(name))
    is_en_gcc_segment = segment in ("gcc", "mena", "gcc_mena", "whales_en", "whale")

    if is_en_or_ar or is_en_gcc_name or is_en_gcc_segment:
        return False, "cis_sim_blocked_for_en_gcc"
    return True, "geo_ok:CIS"


def _extract_attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def is_private_human_tg_target(entity_or_meta: dict[str, Any] | Any) -> tuple[bool, str]:
    """Hard Private-DM-Only gate rejecting channels, groups, bots, deleted accounts, and unverified guesses."""
    if entity_or_meta is None:
        return False, "blocked_missing_identity"

    is_mapping = isinstance(entity_or_meta, Mapping)
    cls_name = type(entity_or_meta).__name__

    # 1. Explicit non-private TL entity classes (Channel, Chat, Forbidden, InputPeerChannel/Chat).
    if not is_mapping and cls_name in (
        "Channel",
        "ChannelForbidden",
        "Chat",
        "ChatForbidden",
        "InputPeerChannel",
        "InputPeerChat",
        "PeerChannel",
        "PeerChat",
    ):
        return False, "blocked_non_private_chat"

    extra = _parse_json_obj(_extract_attr_or_key(entity_or_meta, "extra_json")) if is_mapping else {}
    nested_extra = _parse_json_obj(_extract_attr_or_key(entity_or_meta, "extra")) if is_mapping else {}
    meta_extra = {**nested_extra, **extra}

    def _get(key: str, default: Any = None) -> Any:
        val = _extract_attr_or_key(entity_or_meta, key, None)
        if val is not None:
            return val
        if key in meta_extra:
            return meta_extra[key]
        return default

    # 2. Channel / group / broadcast / megagroup / chat markers.
    for ptype_key in ("peer_type", "entity_type", "chat_type", "tg_entity_type", "type"):
        ptype = str(_get(ptype_key, "") or "").strip().lower()
        if ptype in (
            "channel",
            "chat",
            "group",
            "supergroup",
            "megagroup",
            "gigagroup",
            "broadcast",
            "forum",
        ):
            return False, "blocked_non_private_chat"
        if ptype == "bot":
            return False, "blocked_bot"

    if any(
        bool(_get(flag, False))
        for flag in ("is_channel", "is_group", "broadcast", "megagroup", "gigagroup", "is_broadcast")
    ):
        return False, "blocked_non_private_chat"

    # 3. Bot / deleted / self / scam / fake checks.
    if bool(_get("bot", False)) or bool(_get("is_bot", False)):
        return False, "blocked_bot"
    if bool(_get("deleted", False)) or bool(_get("is_deleted", False)):
        return False, "blocked_deleted_account"
    if bool(_get("is_self", False)):
        return False, "blocked_service_or_self"
    if bool(_get("scam", False)) or bool(_get("is_scam", False)) or bool(_get("fake", False)) or bool(_get("is_fake", False)):
        return False, "blocked_scam_or_fake"

    # 4. Numeric peer/user ID checks (negative IDs = groups/channels in Telegram).
    raw_id = None
    for id_key in ("telegram_user_id", "peer_id", "user_id", "id", "chat_id"):
        cand = _get(id_key)
        if cand is not None and str(cand).strip() != "":
            raw_id = cand
            break
    parsed_id: int | None = None
    if raw_id is not None:
        try:
            parsed_id = int(raw_id)
        except (TypeError, ValueError):
            parsed_id = None
    if parsed_id is not None:
        if parsed_id <= 0:
            return False, "blocked_non_private_chat"
        if parsed_id in _SERVICE_PEER_IDS:
            return False, "blocked_service_or_self"

    # 5. Unverified heuristic handle guess checks (NOTE: never conflate with Telethon User.verified blue check!).
    if any(
        _as_bool_flag(_get(flag, False))
        for flag in ("is_guessed", "guessed", "unverified_guess", "heuristic_guess")
    ):
        return False, "blocked_unverified_guess"
    for ver_flag in ("username_verified", "handle_verified", "is_verified_target", "verified_human"):
        v = _get(ver_flag, None)
        if v is False:
            return False, "blocked_unverified_guess"
    for src_key in ("username_source", "handle_source", "verification_status", "handle_confidence"):
        src_val = str(_get(src_key, "") or "").strip().lower()
        if src_val in _GUESSED_SOURCE_MARKERS:
            return False, "blocked_unverified_guess"

    # 6. Username / URL inspection.
    raw_username = str(_get("username") or _get("telegram_username") or _get("handle") or "").strip()
    explicit_tg_link = str(_get("tg_link") or _get("telegram_url") or "").strip()
    generic_url = str(_get("url") or "").strip()
    raw_tg_link = explicit_tg_link
    if not raw_tg_link and generic_url:
        low_u = generic_url.lower()
        if "t.me/" in low_u or "telegram.me/" in low_u or low_u.startswith("tg://"):
            raw_tg_link = generic_url

    for link_val in (raw_username, raw_tg_link):
        if link_val and _NON_PRIVATE_TG_URL_RE.search(link_val):
            return False, "blocked_non_private_chat"

    clean_handle = raw_username
    if clean_handle:
        low_h = clean_handle.lower()
        for prefix in ("https://t.me/", "http://t.me/", "https://telegram.me/", "http://telegram.me/", "t.me/", "telegram.me/"):
            if low_h.startswith(prefix):
                clean_handle = clean_handle[len(prefix):].split("/", 1)[0].split("?", 1)[0]
                break
        clean_handle = clean_handle.strip().lstrip("@").lower()

    if clean_handle:
        if clean_handle == "replies":
            return False, "blocked_service_or_self"
        if len(clean_handle) >= 4 and clean_handle.endswith("bot"):
            return False, "blocked_bot"
        # For raw unverified dicts (not resolved Telethon User objects), reject obvious public community/channel handles.
        is_resolved_user_obj = (not is_mapping and cls_name == "User") or (
            is_mapping and str(_get("peer_type") or "").strip().lower() == "user" and bool(_get("resolved_user"))
        )
        if not is_resolved_user_obj and _NON_PRIVATE_HANDLE_RE.search(clean_handle):
            return False, "blocked_non_private_chat"

    raw_phone = str(_get("phone") or "").strip()
    if not clean_handle and parsed_id is None and not raw_phone:
        return False, "blocked_missing_identity"

    return True, "private_human_ok"


def evaluate_contact_requirement(req_info: Mapping[str, Any] | dict[str, Any] | None) -> dict[str, Any]:
    """Enforce the $0 Paid Stars policy on pre-flight users.getRequirementsToContact results."""
    info = req_info if isinstance(req_info, Mapping) else {}
    kind = str(info.get("kind") or "unknown").strip().lower()
    raw_stars = info.get("stars_amount", 0)
    try:
        stars_amount = max(0, int(raw_stars or 0))
    except (TypeError, ValueError):
        stars_amount = 0

    # Absolute $0 Paid Stars invariant: NEVER authorize spending Stars under any circumstance.
    if stars_amount > 0 or kind in ("paid_stars", "paid_messages", "allow_payment_required"):
        return {
            "action": "reroute_multichannel",
            "reason": "tg_paid_stars_rerouted",
            "stars_amount": stars_amount,
        }
    if kind in ("premium_only", "premium", "privacy_premium_required"):
        return {
            "action": "require_premium",
            "reason": "tg_premium_required",
            "stars_amount": 0,
        }
    if kind in ("free", "empty", "none"):
        return {
            "action": "send",
            "reason": "free_contact",
            "stars_amount": 0,
        }
    return {
        "action": "send",
        "reason": "requirement_unknown_fallback_send",
        "stars_amount": 0,
    }


def is_phone_direct_allowed_on_account(
    account: Mapping[str, Any] | dict[str, Any] | None,
) -> tuple[bool, str]:
    """Hard ban on ImportContactsRequest on live outreach accounts (allowed ONLY on phone_disposable)."""
    if not isinstance(account, Mapping):
        return False, "missing_account"
    scope = str(account.get("access_scope") or "").strip().lower()
    if scope == "phone_disposable":
        return True, "phone_disposable_allowed"
    return False, f"import_contacts_banned_on_scope:{scope or 'workspace'}"


def _load_active_cooldowns(conn: sqlite3.Connection, now_epoch: float) -> dict[int, float]:
    out: dict[int, float] = {}
    try:
        rows = conn.execute(
            "SELECT key, value FROM kv_settings WHERE key LIKE 'account_cooldown_until:%'"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for k, v in rows:
        try:
            acc_id = int(str(k).split(":", 1)[1])
            until_ts = float(v)
            if until_ts > now_epoch:
                out[acc_id] = until_ts
        except (IndexError, TypeError, ValueError):
            continue
    return out


def _campaign_account_ids(camp: Mapping[str, Any]) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    raw_json = camp.get("account_ids_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                for item in parsed:
                    try:
                        aid = int(item)
                    except (TypeError, ValueError):
                        continue
                    if aid not in seen:
                        seen.add(aid)
                        ids.append(aid)
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid campaign account_ids_json: %s", exc)
    elif isinstance(raw_json, list):
        for item in raw_json:
            try:
                aid = int(item)
            except (TypeError, ValueError):
                continue
            if aid not in seen:
                seen.add(aid)
                ids.append(aid)
    primary = camp.get("account_id")
    if primary is not None:
        try:
            aid = int(primary)
            if aid not in seen:
                seen.add(aid)
                ids.append(aid)
        except (TypeError, ValueError) as exc:
            logger.debug("Invalid campaign account_id=%r: %s", primary, exc)
    return ids


def failover_dead_account_pending(
    conn: sqlite3.Connection,
    dead_account_id: int,
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Atomically reassign Step-0 pending/queued recipients from a dead account to healthy geo-eligible accounts of the same campaign."""
    dead_id = int(dead_account_id)
    now_dt, eff_now = _now_dt_and_iso(now_iso)
    now_epoch = now_dt.timestamp()
    today = eff_now[:10] if len(eff_now) >= 10 else utc_today()

    def _do_failover() -> dict[str, Any]:
        dead_row = conn.execute(
            "SELECT id, provider FROM accounts WHERE id = ?",
            (dead_id,),
        ).fetchone()
        dead_provider = str(as_dict(dead_row).get("provider") or "telegram").strip().lower() if dead_row else "telegram"

        cooldowns = _load_active_cooldowns(conn, now_epoch)

        # Pre-load accounts map inside BEGIN IMMEDIATE to prevent TOCTOU capacity races.
        acc_rows = conn.execute("SELECT * FROM accounts ORDER BY id ASC").fetchall()
        accounts_by_id: dict[int, dict[str, Any]] = {}
        remaining_cap: dict[int, int] = {}
        for raw in acc_rows:
            acc = as_dict(raw)
            aid = int(acc["id"])
            accounts_by_id[aid] = acc
            daily_limit = max(0, int(acc.get("daily_limit") if acc.get("daily_limit") is not None else 20))
            sent_today = int(acc.get("sent_today") or 0) if str(acc.get("sent_date") or "") == today else 0
            remaining_cap[aid] = max(0, daily_limit - sent_today)

        # Count current pending load per account for balanced tie-breaking.
        pending_load: dict[int, int] = {}
        for prow in conn.execute(
            """
            SELECT assigned_account_id, COUNT(*) AS cnt
            FROM campaign_recipients
            WHERE assigned_account_id IS NOT NULL
              AND COALESCE(current_step, 0) = 0
              AND status IN ('pending', 'queued')
            GROUP BY assigned_account_id
            """
        ).fetchall():
            if prow[0] is not None:
                pending_load[int(prow[0])] = int(prow[1] or 0)

        # Count follow-ups (current_step >= 1) pinned to the dead account that MUST NOT be reassigned.
        followup_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM campaign_recipients
            WHERE (assigned_account_id = ? OR sent_account_id = ?)
              AND COALESCE(current_step, 0) >= 1
            """,
            (dead_id, dead_id),
        ).fetchone()
        skipped_followups = int(followup_row[0] or 0) if followup_row else 0

        candidates = conn.execute(
            """
            SELECT id, campaign_id
            FROM campaign_recipients
            WHERE assigned_account_id = ?
              AND COALESCE(current_step, 0) = 0
              AND sent_account_id IS NULL
              AND status IN ('pending', 'queued')
            ORDER BY campaign_id ASC, id ASC
            """,
            (dead_id,),
        ).fetchall()

        camp_cache: dict[int, dict[str, Any]] = {}
        eligible_by_campaign: dict[int, list[int]] = {}
        reassignments: list[dict[str, int]] = []
        by_target: dict[int, int] = {}
        by_campaign: dict[int, int] = {}
        unassigned_count = 0

        def _get_campaign_healthy_pool(cid: int) -> list[int]:
            if cid in eligible_by_campaign:
                return eligible_by_campaign[cid]
            crow = conn.execute("SELECT * FROM campaigns WHERE id = ?", (cid,)).fetchone()
            camp = as_dict(crow) if crow is not None else {}
            kv_rows = conn.execute(
                "SELECT key, value FROM kv_settings WHERE key IN (?, ?)",
                (f"campaign_block_cis_sim:{cid}", f"campaign_allow_cis_sim:{cid}"),
            ).fetchall()
            for kv_r in kv_rows:
                kv_k = str(kv_r[0] or "")
                kv_v = str(kv_r[1] or "").strip().lower() in ("1", "true", "yes")
                if kv_k.startswith("campaign_block_cis_sim:") and kv_v:
                    camp["block_cis_sim_for_en"] = True
                elif kv_k.startswith("campaign_allow_cis_sim:") and kv_v:
                    camp["allow_cis_sim_for_en"] = True
            camp_cache[cid] = camp
            pool: list[int] = []
            for aid in _campaign_account_ids(camp):
                if aid == dead_id:
                    continue
                acc = accounts_by_id.get(aid)
                if not acc:
                    continue
                if str(acc.get("status") or "").strip().lower() != "connected":
                    continue
                health_val = str(acc.get("health") or "active").strip().lower()
                if health_val != "active":
                    continue
                acc_provider = str(acc.get("provider") or "telegram").strip().lower()
                if acc_provider != dead_provider:
                    continue
                if aid in cooldowns:
                    continue
                geo_ok, _geo_reason = is_account_geo_allowed_for_campaign(acc, camp)
                if not geo_ok:
                    continue
                pool.append(aid)
            eligible_by_campaign[cid] = pool
            return pool

        for row in candidates:
            rec_id = int(row[0])
            cid = int(row[1])
            pool = _get_campaign_healthy_pool(cid)
            avail = [aid for aid in pool if remaining_cap.get(aid, 0) > 0]
            if not avail:
                unassigned_count += 1
                continue
            # Balanced selection: highest remaining daily capacity, then lowest pending load, then lowest id.
            target_id = min(
                avail,
                key=lambda aid: (-remaining_cap.get(aid, 0), pending_load.get(aid, 0), aid),
            )
            cur = conn.execute(
                """
                UPDATE campaign_recipients
                SET assigned_account_id = ?, updated_at = ?
                WHERE id = ?
                  AND assigned_account_id = ?
                  AND COALESCE(current_step, 0) = 0
                  AND sent_account_id IS NULL
                  AND status IN ('pending', 'queued')
                """,
                (target_id, eff_now, rec_id, dead_id),
            )
            if cur.rowcount == 1:
                remaining_cap[target_id] = max(0, remaining_cap.get(target_id, 0) - 1)
                pending_load[target_id] = pending_load.get(target_id, 0) + 1
                by_target[target_id] = by_target.get(target_id, 0) + 1
                by_campaign[cid] = by_campaign.get(cid, 0) + 1
                reassignments.append(
                    {
                        "recipient_id": rec_id,
                        "campaign_id": cid,
                        "from_account_id": dead_id,
                        "to_account_id": target_id,
                    }
                )
            else:
                unassigned_count += 1

        return {
            "ok": True,
            "dead_account_id": dead_id,
            "reassigned": len(reassignments),
            "unassigned": unassigned_count,
            "skipped_followups": skipped_followups,
            "by_target_account": by_target,
            "by_campaign": by_campaign,
            "reassigned_recipient_ids": [item["recipient_id"] for item in reassignments],
            "assignments": reassignments,
            "updated_at": eff_now,
        }

    return run_wal_immediate(conn, _do_failover)


def _load_spambot_hits_by_account(conn: sqlite3.Connection, cutoff_iso: str) -> dict[int, int]:
    hits: dict[int, int] = {}
    try:
        row = conn.execute(
            "SELECT value FROM kv_settings WHERE key = 'account_health_alerts_log'"
        ).fetchone()
        if row and row[0]:
            parsed = json.loads(str(row[0]))
            if isinstance(parsed, list):
                for ev in parsed:
                    if not isinstance(ev, dict):
                        continue
                    aid = ev.get("account_id")
                    if aid is None:
                        continue
                    ev_at = str(ev.get("created_at") or "")
                    if ev_at and ev_at < cutoff_iso:
                        continue
                    if str(ev.get("health") or "").lower() == "frozen" or _is_spambot_text(ev.get("last_error")):
                        aid_int = int(aid)
                        hits[aid_int] = hits.get(aid_int, 0) + 1
    except (sqlite3.OperationalError, TypeError, ValueError) as exc:
        logger.debug("Failed loading account_health_alerts_log: %s", exc)

    try:
        kv_rows = conn.execute(
            "SELECT key, value FROM kv_settings WHERE key LIKE 'account_spambot_hits:%'"
        ).fetchall()
        for k, v in kv_rows:
            try:
                aid_int = int(str(k).split(":", 1)[1])
                cnt = int(float(v))
                if cnt > hits.get(aid_int, 0):
                    hits[aid_int] = cnt
            except (IndexError, TypeError, ValueError):
                continue
    except sqlite3.OperationalError as exc:
        logger.debug("kv_settings unavailable for spambot hits: %s", exc)

    try:
        cr_rows = conn.execute(
            """
            SELECT COALESCE(sent_account_id, assigned_account_id) AS aid, error_text
            FROM campaign_recipients
            WHERE COALESCE(sent_account_id, assigned_account_id) IS NOT NULL
              AND error_text IS NOT NULL
              AND COALESCE(updated_at, created_at) >= ?
            """,
            (cutoff_iso,),
        ).fetchall()
        err_counts: dict[int, int] = {}
        for aid, err_txt in cr_rows:
            if aid is not None and _is_spambot_text(err_txt):
                aid_int = int(aid)
                err_counts[aid_int] = err_counts.get(aid_int, 0) + 1
        for aid_int, cnt in err_counts.items():
            hits[aid_int] = max(hits.get(aid_int, 0), cnt)
    except sqlite3.OperationalError as exc:
        logger.debug("campaign_recipients unavailable for spambot hits: %s", exc)

    return hits


def _load_unread_drop_flags(conn: sqlite3.Connection, now_epoch: float) -> set[int]:
    flagged: set[int] = set()
    try:
        rows = conn.execute(
            "SELECT key, value FROM kv_settings WHERE key LIKE 'account_unread_drop_flag:%'"
        ).fetchall()
    except sqlite3.OperationalError:
        return flagged
    for k, v in rows:
        try:
            aid = int(str(k).split(":", 1)[1])
        except (IndexError, TypeError, ValueError):
            continue
        meta = _parse_json_obj(v)
        until_ts = meta.get("until_ts")
        if until_ts is not None:
            try:
                if float(until_ts) > now_epoch:
                    flagged.add(aid)
                continue
            except (TypeError, ValueError):
                pass
        try:
            if float(v) > now_epoch:
                flagged.add(aid)
        except (TypeError, ValueError):
            if _as_bool_flag(v):
                flagged.add(aid)
    return flagged


def _is_positive_reply_signal(
    *,
    ai_intent: str | None,
    lead_status: str | None,
    last_in_text: str | None,
) -> bool:
    intent = str(ai_intent or "").strip().lower()
    if intent in _NEGATIVE_AI_INTENTS:
        return False
    if intent in _POSITIVE_AI_INTENTS:
        return True
    lstatus = str(lead_status or "").strip().lower()
    if lstatus in _NEGATIVE_LEAD_STATUSES:
        return False
    if lstatus in _POSITIVE_LEAD_STATUSES:
        return True
    txt = str(last_in_text or "").strip()
    if txt and _NEGATIVE_REPLY_TEXT_RE.search(txt):
        return False
    # If we know there was a reply and neither AI intent, lead status, nor text is negative, treat as positive.
    return bool(txt)


def build_account_pool_health_matrix(
    conn: sqlite3.Connection,
    *,
    days: int = 7,
    now_iso: str | None = None,
    min_sends: int = 15,
    drop_ratio: float = 0.50,
    provider: str | None = "telegram",
) -> dict[str, Any]:
    """Compute per-account 7d send/read/reply/SpamBot/SIM-geo health matrix and pool median read rate."""
    lookback_days = max(1, int(days or 7))
    now_dt, eff_now = _now_dt_and_iso(now_iso)
    now_epoch = now_dt.timestamp()
    today = eff_now[:10] if len(eff_now) >= 10 else utc_today()
    cutoff_dt = now_dt - timedelta(days=lookback_days)
    cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%S")

    if provider:
        acc_rows = conn.execute(
            "SELECT * FROM accounts WHERE lower(COALESCE(provider, 'telegram')) = ? ORDER BY id ASC",
            (str(provider).strip().lower(),),
        ).fetchall()
    else:
        acc_rows = conn.execute("SELECT * FROM accounts ORDER BY id ASC").fetchall()

    accounts_list = [as_dict(r) for r in acc_rows]
    acc_ids = {int(a["id"]) for a in accounts_list}

    cooldowns = _load_active_cooldowns(conn, now_epoch)
    persisted_drop_flags = _load_unread_drop_flags(conn, now_epoch)
    spambot_hits_map = _load_spambot_hits_by_account(conn, cutoff_iso)

    dlg_cols = _table_columns(conn, "dialogs")
    cr_cols = _table_columns(conn, "campaign_recipients")
    lead_cols = _table_columns(conn, "leads")

    has_read_outbox = "read_outbox_max_id" in dlg_cols
    has_ai_intent = "ai_intent" in dlg_cols
    has_cr_read_at = "read_at" in cr_cols

    # Index dialog message stats (out/in counts, min/max out tg_msg_id, last_in_text).
    dlg_msg_stats: dict[int, dict[str, Any]] = {}
    try:
        for mrow in conn.execute(
            """
            SELECT
                dialog_id,
                SUM(CASE WHEN direction = 'out' AND sent_at >= ? THEN 1 ELSE 0 END) AS out_recent,
                MIN(CASE WHEN direction = 'out' AND COALESCE(telegram_message_id, 0) > 0 THEN telegram_message_id END) AS min_out_tg_id,
                MAX(CASE WHEN direction = 'out' AND COALESCE(telegram_message_id, 0) > 0 THEN telegram_message_id END) AS max_out_tg_id,
                SUM(CASE WHEN direction = 'in' AND sent_at >= ? THEN 1 ELSE 0 END) AS in_recent,
                MAX(CASE WHEN direction = 'in' THEN sent_at END) AS last_in_at
            FROM messages
            GROUP BY dialog_id
            """,
            (cutoff_iso, cutoff_iso),
        ).fetchall():
            did = int(mrow[0])
            dlg_msg_stats[did] = {
                "out_recent": int(mrow[1] or 0),
                "min_out_tg_id": int(mrow[2] or 0),
                "max_out_tg_id": int(mrow[3] or 0),
                "in_recent": int(mrow[4] or 0),
                "last_in_at": str(mrow[5] or ""),
                "last_in_text": "",
            }
        for trow in conn.execute(
            """
            SELECT m.dialog_id, m.text
            FROM messages m
            WHERE m.direction = 'in'
              AND m.id = (
                  SELECT m2.id FROM messages m2
                  WHERE m2.dialog_id = m.dialog_id AND m2.direction = 'in'
                  ORDER BY m2.sent_at DESC, m2.id DESC
                  LIMIT 1
              )
            """
        ).fetchall():
            did = int(trow[0])
            if did in dlg_msg_stats:
                dlg_msg_stats[did]["last_in_text"] = str(trow[1] or "")
    except sqlite3.OperationalError as exc:
        logger.debug("messages table query skipped in health matrix: %s", exc)
    dialogs_by_id: dict[int, dict[str, Any]] = {}
    dlg_by_acc_lead: dict[tuple[int, int], int] = {}
    dlg_by_acc_peer: dict[tuple[int, int], int] = {}
    dlg_by_acc_uname: dict[tuple[int, str], int] = {}

    read_outbox_sql = "COALESCE(d.read_outbox_max_id, 0) AS read_outbox_max_id" if has_read_outbox else "0 AS read_outbox_max_id"
    ai_intent_sql = "d.ai_intent AS ai_intent" if has_ai_intent else "NULL AS ai_intent"
    lead_status_sql = "l.status AS lead_status" if "status" in lead_cols else "NULL AS lead_status"

    try:
        for drow in conn.execute(
            f"""
            SELECT d.id, d.account_id, d.lead_id, d.peer_id, lower(COALESCE(d.username, '')) AS uname,
                   COALESCE(d.last_from_peer, 0) AS last_from_peer,
                   {read_outbox_sql},
                   {ai_intent_sql},
                   {lead_status_sql}
            FROM dialogs d
            LEFT JOIN leads l ON l.id = d.lead_id
            WHERE COALESCE(d.peer_type, 'user') = 'user'
            ORDER BY COALESCE(d.last_message_at, d.updated_at) DESC, d.id DESC
            """
        ).fetchall():
            d = as_dict(drow)
            did = int(d["id"])
            aid = int(d["account_id"])
            if aid not in acc_ids:
                continue
            dialogs_by_id[did] = d
            if d.get("lead_id") is not None:
                dlg_by_acc_lead.setdefault((aid, int(d["lead_id"])), did)
            if d.get("peer_id") is not None:
                dlg_by_acc_peer.setdefault((aid, int(d["peer_id"])), did)
            uname = str(d.get("uname") or "").strip().lstrip("@").lower()
            if uname:
                dlg_by_acc_uname.setdefault((aid, uname), did)
    except sqlite3.OperationalError as exc:
        logger.debug("dialogs table query skipped in health matrix: %s", exc)

    # Lead statuses map for recipients without a dialog row.
    lead_status_map: dict[int, str] = {}
    if "status" in lead_cols:
        try:
            for lrow in conn.execute("SELECT id, status FROM leads").fetchall():
                lead_status_map[int(lrow[0])] = str(lrow[1] or "")
        except sqlite3.OperationalError as exc:
            logger.debug("leads status query skipped in health matrix: %s", exc)

    stats_by_acc: dict[int, dict[str, int]] = {
        aid: {"sent_7d": 0, "read_7d": 0, "reply_7d": 0, "positive_reply_7d": 0}
        for aid in acc_ids
    }
    covered_dialog_ids: set[int] = set()

    def _dialog_read_and_reply(did: int | None, *, sent_after: str = "") -> tuple[bool, bool, bool]:
        if did is None or did not in dialogs_by_id:
            return False, False, False
        d = dialogs_by_id[did]
        ms = dlg_msg_stats.get(did) or {}
        in_recent = int(ms.get("in_recent") or 0)
        last_in_at = str(ms.get("last_in_at") or "")
        replied = bool(
            int(d.get("last_from_peer") or 0) == 1
            or (in_recent > 0 and (not sent_after or not last_in_at or last_in_at >= sent_after))
        )
        outbox_max = int(d.get("read_outbox_max_id") or 0)
        min_out_tg = int(ms.get("min_out_tg_id") or 0)
        max_out_tg = int(ms.get("max_out_tg_id") or 0)
        is_read = bool(
            replied
            or (
                outbox_max > 0
                and (
                    (min_out_tg > 0 and outbox_max >= min_out_tg)
                    or (max_out_tg > 0 and outbox_max >= max_out_tg)
                    or (min_out_tg == 0 and max_out_tg == 0)
                )
            )
        )
        is_pos = False
        if replied:
            is_pos = _is_positive_reply_signal(
                ai_intent=d.get("ai_intent"),
                lead_status=d.get("lead_status"),
                last_in_text=ms.get("last_in_text"),
            )
        return is_read, replied, is_pos

    # 1. Aggregate sent/read/reply from campaign_recipients within lookback window.
    cr_read_at_sql = "cr.read_at AS read_at" if has_cr_read_at else "NULL AS read_at"
    try:
        cr_rows = conn.execute(
            f"""
            SELECT cr.id,
                   COALESCE(cr.sent_account_id, cr.assigned_account_id) AS aid,
                   cr.lead_id, cr.telegram_user_id, cr.username, cr.status,
                   cr.last_sent_at, cr.updated_at,
                   {cr_read_at_sql}
            FROM campaign_recipients cr
            WHERE COALESCE(cr.sent_account_id, cr.assigned_account_id) IS NOT NULL
              AND (COALESCE(cr.current_step, 0) >= 1 OR cr.last_sent_at IS NOT NULL)
              AND COALESCE(cr.last_sent_at, cr.updated_at) >= ?
            """,
            (cutoff_iso,),
        ).fetchall()
        for raw_cr in cr_rows:
            cr = as_dict(raw_cr)
            aid = int(cr["aid"])
            if aid not in stats_by_acc:
                continue
            lid = int(cr["lead_id"]) if cr.get("lead_id") is not None else None
            tuid = int(cr["telegram_user_id"]) if cr.get("telegram_user_id") is not None else None
            uname = str(cr.get("username") or "").strip().lstrip("@").lower()

            did = None
            if lid is not None:
                did = dlg_by_acc_lead.get((aid, lid))
            if did is None and tuid is not None:
                did = dlg_by_acc_peer.get((aid, tuid))
            if did is None and uname:
                did = dlg_by_acc_uname.get((aid, uname))
            if did is not None:
                covered_dialog_ids.add(did)

            sent_ts = str(cr.get("last_sent_at") or "")
            d_read, d_replied, d_pos = _dialog_read_and_reply(did, sent_after=sent_ts)
            status_low = str(cr.get("status") or "").strip().lower()
            replied = bool(status_low == "replied" or d_replied)
            is_read = bool(replied or str(cr.get("read_at") or "").strip() or d_read)
            if replied:
                if did is not None:
                    is_pos = d_pos
                else:
                    lstatus = lead_status_map.get(lid, "") if lid is not None else ""
                    is_pos = lstatus.strip().lower() not in _NEGATIVE_LEAD_STATUSES
            else:
                is_pos = False

            bucket = stats_by_acc[aid]
            bucket["sent_7d"] += 1
            if is_read:
                bucket["read_7d"] += 1
            if replied:
                bucket["reply_7d"] += 1
            if is_pos:
                bucket["positive_reply_7d"] += 1
    except sqlite3.OperationalError as exc:
        logger.debug("campaign_recipients query skipped in health matrix: %s", exc)

    # 2. Include any direct outgoing dialogs in the window not already covered by campaign_recipients.
    for did, d in dialogs_by_id.items():
        if did in covered_dialog_ids:
            continue
        ms = dlg_msg_stats.get(did) or {}
        if int(ms.get("out_recent") or 0) <= 0:
            continue
        aid = int(d["account_id"])
        if aid not in stats_by_acc:
            continue
        d_read, d_replied, d_pos = _dialog_read_and_reply(did)
        bucket = stats_by_acc[aid]
        bucket["sent_7d"] += 1
        if d_read:
            bucket["read_7d"] += 1
        if d_replied:
            bucket["reply_7d"] += 1
        if d_pos:
            bucket["positive_reply_7d"] += 1

    # Compute per-account rows first, then pool median read rate and unread-drop flags.
    prelim_rows: list[dict[str, Any]] = []
    for acc in accounts_list:
        aid = int(acc["id"])
        st = stats_by_acc[aid]
        sent_7d = st["sent_7d"]
        read_7d = st["read_7d"]
        reply_7d = st["reply_7d"]
        pos_reply_7d = st["positive_reply_7d"]
        read_rate_pct = round((read_7d / sent_7d) * 100.0, 1) if sent_7d > 0 else 0.0
        pos_rate_pct = round((pos_reply_7d / sent_7d) * 100.0, 1) if sent_7d > 0 else 0.0

        health_val = str(acc.get("health") or "active").strip().lower()
        spambot_hits = int(spambot_hits_map.get(aid, 0))
        if spambot_hits == 0 and (health_val == "frozen" or _is_spambot_text(acc.get("last_error"))):
            spambot_hits = 1

        cd_epoch = cooldowns.get(aid)
        cd_iso = (
            datetime.fromtimestamp(cd_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            if cd_epoch is not None
            else None
        )

        created_dt = _parse_iso_dt(acc.get("created_at"))
        age_days = max(0.0, (now_dt - created_dt).total_seconds() / 86400.0) if created_dt else 0.0
        daily_limit = max(0, int(acc.get("daily_limit") if acc.get("daily_limit") is not None else 20))
        sent_today = int(acc.get("sent_today") or 0) if str(acc.get("sent_date") or "") == today else 0

        prelim_rows.append(
            {
                "id": aid,
                "account_id": aid,
                "phone": acc.get("phone"),
                "telegram_username": acc.get("telegram_username"),
                "telegram_name": acc.get("telegram_name"),
                "provider": str(acc.get("provider") or "telegram").strip().lower(),
                "status": acc.get("status"),
                "access_scope": acc.get("access_scope") or "workspace",
                "sim_geo": classify_account_sim_geo(acc.get("phone")),
                "health": health_val,
                "daily_limit": daily_limit,
                "sent_today": sent_today,
                "sent_7d": sent_7d,
                "read_7d": read_7d,
                "read_rate_pct": read_rate_pct,
                "reply_7d": reply_7d,
                "positive_reply_7d": pos_reply_7d,
                "positive_reply_rate_pct": pos_rate_pct,
                "spambot_hits": spambot_hits,
                "unread_drop_flagged": False,
                "cooldown_until": cd_iso,
                "cooldown_until_epoch": cd_epoch,
                "age_days": round(age_days, 2),
                "in_warmup": age_days < 14.0,
            }
        )

    established_rates = [r["read_rate_pct"] for r in prelim_rows if r["sent_7d"] >= min_sends]
    nonzero_rates = [r["read_rate_pct"] for r in prelim_rows if r["sent_7d"] > 0]
    median_sample = established_rates if len(established_rates) >= 2 else nonzero_rates
    pool_median = round(float(statistics.median(median_sample)), 1) if median_sample else 0.0
    threshold = pool_median * (1.0 - float(drop_ratio))

    auto_paused_ids: list[int] = []
    for row in prelim_rows:
        aid = int(row["account_id"])
        live_drop = bool(
            row["sent_7d"] >= min_sends
            and pool_median > 0.0
            and row["read_rate_pct"] < threshold
        )
        is_flagged = bool(live_drop or aid in persisted_drop_flags)
        row["unread_drop_flagged"] = is_flagged
        if is_flagged:
            auto_paused_ids.append(aid)

    return {
        "days": lookback_days,
        "generated_at": eff_now,
        "accounts": prelim_rows,
        "pool_median_read_rate_pct": pool_median,
        "auto_paused_ids": sorted(auto_paused_ids),
    }


def detect_and_cooldown_unread_drop(
    conn: sqlite3.Connection,
    *,
    min_sends: int = 15,
    drop_ratio: float = 0.50,
    cooldown_hours: int = 72,
    days: int = 7,
    now_iso: str | None = None,
) -> list[int]:
    """Flag accounts whose 7d read_rate drops below pool_median * (1 - drop_ratio) and set 72h cooldown in kv_settings."""
    now_dt, eff_now = _now_dt_and_iso(now_iso)
    now_epoch = now_dt.timestamp()
    new_until_ts = now_epoch + max(1.0, float(cooldown_hours)) * 3600.0

    def _do_detect() -> tuple[list[int], dict[int, float]]:
        matrix = build_account_pool_health_matrix(
            conn,
            days=days,
            now_iso=eff_now,
            min_sends=min_sends,
            drop_ratio=drop_ratio,
        )
        pool_median = float(matrix.get("pool_median_read_rate_pct") or 0.0)
        if pool_median <= 0.0:
            return [], {}
        threshold = pool_median * (1.0 - float(drop_ratio))
        existing_cooldowns = _load_active_cooldowns(conn, now_epoch)

        flagged: list[int] = []
        until_map: dict[int, float] = {}
        for row in matrix.get("accounts") or []:
            if str(row.get("status") or "").strip().lower() != "connected":
                continue
            if str(row.get("health") or "active").strip().lower() in ("banned", "unauthorized"):
                continue
            sent_7d = int(row.get("sent_7d") or 0)
            read_rate_pct = float(row.get("read_rate_pct") or 0.0)
            if sent_7d < int(min_sends):
                continue
            if read_rate_pct >= threshold:
                continue

            aid = int(row["account_id"])
            eff_until = max(float(existing_cooldowns.get(aid) or 0.0), new_until_ts)
            conn.execute(
                """
                INSERT INTO kv_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (f"account_cooldown_until:{aid}", str(eff_until), eff_now),
            )
            flag_payload = json.dumps(
                {
                    "flagged_at": eff_now,
                    "until_ts": eff_until,
                    "read_rate_pct": read_rate_pct,
                    "pool_median_read_rate_pct": pool_median,
                    "threshold_pct": round(threshold, 2),
                    "sent_7d": sent_7d,
                    "cooldown_hours": int(cooldown_hours),
                },
                ensure_ascii=False,
            )
            conn.execute(
                """
                INSERT INTO kv_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (f"account_unread_drop_flag:{aid}", flag_payload, eff_now),
            )
            flagged.append(aid)
            until_map[aid] = eff_until
        return flagged, until_map

    flagged_ids, synced_until_map = run_wal_immediate(conn, _do_detect)

    # Keep app.outreach in-memory cooldown cache synchronized if already imported.
    outreach_mod = sys.modules.get("app.outreach")
    if outreach_mod is not None and hasattr(outreach_mod, "set_account_cooldown_until"):
        for aid in flagged_ids:
            try:
                eff_until = synced_until_map.get(aid, new_until_ts)
                outreach_mod.set_account_cooldown_until(conn, aid, eff_until)
            except Exception as exc:
                logger.debug("Failed syncing outreach cooldown cache for acc=%s: %s", aid, exc)

    return sorted(flagged_ids)


def plan_a2a_warmup_pairs(
    conn: sqlite3.Connection,
    *,
    max_pairs: int = 5,
    warmup_days: int = 14,
    now_iso: str | None = None,
) -> list[dict[str, Any]]:
    """Pair accounts in warmup (< 14d) with healthy accounts for safe conversational A2A warmup ticks."""
    cap = max(0, int(max_pairs or 0))
    if cap == 0:
        return []
    now_dt, _eff_now = _now_dt_and_iso(now_iso)
    now_epoch = now_dt.timestamp()
    cooldowns = _load_active_cooldowns(conn, now_epoch)

    rows = conn.execute(
        """
        SELECT * FROM accounts
        WHERE status = 'connected'
          AND lower(COALESCE(health, 'active')) = 'active'
          AND lower(COALESCE(provider, 'telegram')) = 'telegram'
          AND COALESCE(session_path, '') NOT LIKE 'data/sessions/demo%'
        ORDER BY id ASC
        """
    ).fetchall()

    warmup_pool: list[tuple[dict[str, Any], float]] = []
    mature_pool: list[tuple[dict[str, Any], float]] = []
    for raw in rows:
        acc = as_dict(raw)
        aid = int(acc["id"])
        if aid in cooldowns:
            continue
        created_dt = _parse_iso_dt(acc.get("created_at"))
        age_days = max(0.0, (now_dt - created_dt).total_seconds() / 86400.0) if created_dt else 0.0
        if age_days < float(warmup_days):
            warmup_pool.append((acc, age_days))
        else:
            mature_pool.append((acc, age_days))

    if not warmup_pool:
        return []

    def _same_nonempty_proxy(a: dict[str, Any], b: dict[str, Any]) -> bool:
        pa = str(a.get("proxy_url") or "").strip()
        pb = str(b.get("proxy_url") or "").strip()
        return bool(pa and pb and pa == pb)

    def _same_tg_uid(a: dict[str, Any], b: dict[str, Any]) -> bool:
        ua = a.get("telegram_user_id")
        ub = b.get("telegram_user_id")
        return bool(ua is not None and ub is not None and int(ua) == int(ub))

    def _make_pair(w_acc: dict[str, Any], w_age: float, p_acc: dict[str, Any], p_age: float) -> dict[str, Any]:
        return {
            "warmup_account_id": int(w_acc["id"]),
            "partner_account_id": int(p_acc["id"]),
            "warmup_phone": w_acc.get("phone"),
            "partner_phone": p_acc.get("phone"),
            "warmup_username": w_acc.get("telegram_username"),
            "partner_username": p_acc.get("telegram_username"),
            "warmup_sim_geo": classify_account_sim_geo(w_acc.get("phone")),
            "partner_sim_geo": classify_account_sim_geo(p_acc.get("phone")),
            "warmup_age_days": round(w_age, 2),
            "partner_age_days": round(p_age, 2),
            "partner_is_mature": bool(p_age >= float(warmup_days)),
            "recommended_daily_ticks": 2 if w_age < 7.0 else 4,
            "recommended_min_delay_sec": 1800,
        }

    pairs: list[dict[str, Any]] = []
    partner_usage: dict[int, int] = {int(p["id"]): 0 for p, _ in mature_pool}
    paired_warmup_ids: set[int] = set()

    # Phase 1: pair warmup (< 14d) accounts with mature healthy (>= 14d) accounts, balancing partner load.
    if mature_pool:
        for w_acc, w_age in warmup_pool:
            if len(pairs) >= cap:
                break
            wid = int(w_acc["id"])
            candidates = [
                (p_acc, p_age)
                for p_acc, p_age in mature_pool
                if int(p_acc["id"]) != wid and not _same_tg_uid(w_acc, p_acc)
            ]
            if not candidates:
                continue
            # Prefer partners with a different proxy and lowest usage count.
            p_acc, p_age = min(
                candidates,
                key=lambda item: (
                    1 if _same_nonempty_proxy(w_acc, item[0]) else 0,
                    partner_usage.get(int(item[0]["id"]), 0),
                    int(item[0]["id"]),
                ),
            )
            pid = int(p_acc["id"])
            partner_usage[pid] = partner_usage.get(pid, 0) + 1
            paired_warmup_ids.add(wid)
            pairs.append(_make_pair(w_acc, w_age, p_acc, p_age))

    # Phase 2: if no mature accounts exist, safely pair remaining warmup accounts with each other.
    if not mature_pool and len(pairs) < cap:
        remaining = [(w, age) for w, age in warmup_pool if int(w["id"]) not in paired_warmup_ids]
        used_in_p2: set[int] = set()
        for idx, (w_acc, w_age) in enumerate(remaining):
            if len(pairs) >= cap:
                break
            wid = int(w_acc["id"])
            if wid in used_in_p2:
                continue
            partner_choice = None
            for p_acc, p_age in remaining[idx + 1:]:
                pid = int(p_acc["id"])
                if pid in used_in_p2 or pid == wid or _same_tg_uid(w_acc, p_acc):
                    continue
                if partner_choice is None or (
                    _same_nonempty_proxy(w_acc, partner_choice[0])
                    and not _same_nonempty_proxy(w_acc, p_acc)
                ):
                    partner_choice = (p_acc, p_age)
                    if not _same_nonempty_proxy(w_acc, p_acc):
                        break
            if partner_choice is not None:
                p_acc, p_age = partner_choice
                used_in_p2.add(wid)
                used_in_p2.add(int(p_acc["id"]))
                pairs.append(_make_pair(w_acc, w_age, p_acc, p_age))

    return pairs
