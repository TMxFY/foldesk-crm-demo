from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import ssl
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from app.db import (
    ROOT,
    UNQUALIFIED_STATUS_ALIASES,
    as_dict,
    clean_tg_username_lookup,
    is_recipient_contacted_outreach,
    locked_conn,
    sql_norm_tg_username_expr,
    utc_now,
)
from app.reminders import complete_reminder, list_reminders, normalize_due

logger = logging.getLogger(__name__)

TELEGRAM_SERVICE_PEER_IDS = frozenset({777000, 178220800, 1271266957, 93372553})
TELEGRAM_SERVICE_USERNAMES = frozenset({"telegram", "replies", "spambot", "botfather"})
INTERNAL_TEAM_USERNAMES = frozenset(
    {
        "vladwilhelm",
        "korznikov_timofei",
        "tim_cros",
        "tim_korznikov",
        "realbyme_m",
        "subscale",
        "make1tlo",
        "saburowe",
        "saabath",
        "otv73",
        "bobkovartur",
        "softugccollegabot",
        "soctugcaccbot",
        "spambot",
        "botfather",
        "replies",
        "telegram",
    }
)
CLOSED_LEAD_STATUSES = frozenset({"won", "lost"}) | UNQUALIFIED_STATUS_ALIASES
CLOSED_AIRTABLE_STATUSES = (
    frozenset({"signed", "cancelled", "canceled", "closed won", "closed lost"})
    | UNQUALIFIED_STATUS_ALIASES
)
_BOT_USERNAME_SUFFIX_RE = re.compile(
    r"(?:_bot|(?:collega|crm|outreach|notify|alert|helper|support|shop|futurology|acc)bot)$",
    re.IGNORECASE,
)


def extract_bot_user_id_from_token(token: str | None) -> int | None:
    raw = str(token or "").strip()
    if ":" not in raw:
        return None
    prefix = raw.split(":", 1)[0].strip()
    if prefix.isdigit():
        val = int(prefix)
        return val if val > 0 else None
    return None


def is_likely_telegram_bot_username(username: str | None) -> bool:
    clean = str(username or "").strip().lstrip("@").lower()
    if not clean:
        return False
    if clean in {"replies"}:
        return True
    if len(clean) >= 4 and clean.endswith("bot") and re.fullmatch(r"[a-z0-9_]{4,32}", clean):
        return True
    return bool(_BOT_USERNAME_SUFFIX_RE.search(clean))


def is_bot_or_service_telegram_username(username: str | None) -> bool:
    clean = str(username or "").strip().lstrip("@").lower()
    if not clean:
        return False
    return clean in TELEGRAM_SERVICE_USERNAMES or is_likely_telegram_bot_username(clean)


def is_closed_lead_status(
    status: str | None,
    airtable_status: str | None = None,
    *,
    won_only: bool = False,
) -> bool:
    st = str(status or "").strip().lower()
    at = str(airtable_status or "").strip().lower()
    if won_only:
        return st == "won" or at in {"signed", "closed won"}
    return st in CLOSED_LEAD_STATUSES or at in CLOSED_AIRTABLE_STATUSES


def _extract_handle_username_and_phone(
    handle: str | None,
    *,
    allow_bare_username: bool = False,
) -> tuple[str | None, str | None]:
    raw = str(handle or "").strip()
    if not raw or raw.lower() == "unknown" or raw.startswith(("id:", "#")):
        return None, None
    if raw.startswith("@"):
        u = raw[1:].strip()
        if re.fullmatch(r"[A-Za-z0-9_]{3,32}", u):
            return u, None
        return None, None
    digits = re.sub(r"\D", "", raw)
    if (raw.startswith("+") or raw.isdigit()) and len(digits) >= 7:
        return None, digits[-15:]
    if allow_bare_username and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", raw):
        return raw, None
    return None, None


def _table_exists(conn, table: str) -> bool:
    if conn is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def build_ineligible_peer_context(conn) -> dict:
    token, chat_id = resolve_colleague_bot_credentials(conn)
    bot_uid = extract_bot_user_id_from_token(token)
    operator_chat_id: int | None = None
    if chat_id and str(chat_id).strip().lstrip("-").isdigit():
        try:
            operator_chat_id = int(str(chat_id).strip())
        except ValueError:
            operator_chat_id = None
    acc_uids: set[int] = set()
    acc_unames: set[str] = set()
    acc_phones: set[str] = set()
    if conn is not None and _table_exists(conn, "accounts"):
        for arow in conn.execute(
            "SELECT id, telegram_user_id, telegram_username, phone FROM accounts"
        ).fetchall():
            a_uid = arow["telegram_user_id"]
            if a_uid is not None:
                acc_uids.add(int(a_uid))
            a_uname = clean_tg_username_lookup(arow["telegram_username"])
            if a_uname:
                acc_unames.add(a_uname)
            a_pdigits = re.sub(r"\D", "", str(arow["phone"] or ""))
            if len(a_pdigits) >= 7:
                acc_phones.add(a_pdigits[-15:])
    return {
        "bot_uid": bot_uid,
        "operator_chat_id": operator_chat_id,
        "acc_uids": acc_uids,
        "acc_unames": acc_unames,
        "acc_phones": acc_phones,
    }


def is_ineligible_reply_notify_peer(
    conn,
    *,
    peer_id: int | None = None,
    username: str | None = None,
    lead_handle: str | None = None,
    phone: str | None = None,
    account_id: int | None = None,
    account_handle: str | None = None,
    is_bot: bool = False,
    preloaded_ctx: dict | None = None,
) -> tuple[bool, str]:
    """Single source of truth for peers that must NEVER trigger lead-reply alerts."""
    if is_bot:
        return True, "telegram_bot"

    clean_peer = int(peer_id) if peer_id is not None else None
    if clean_peer is not None and clean_peer in TELEGRAM_SERVICE_PEER_IDS:
        return True, "telegram_service_peer"

    raw_user, raw_u_phone = _extract_handle_username_and_phone(
        username, allow_bare_username=True
    )
    hdl_user, hdl_phone = _extract_handle_username_and_phone(
        lead_handle, allow_bare_username=False
    )
    candidate_users = [u for u in (raw_user, hdl_user) if u]

    raw_phone_digits = re.sub(r"\D", "", str(phone or ""))
    norm_phone_digits = (
        raw_phone_digits[-15:]
        if len(raw_phone_digits) >= 7
        else (hdl_phone or raw_u_phone or "")
    )

    for cu in candidate_users:
        if is_likely_telegram_bot_username(cu):
            return True, "telegram_bot_username"

    acc_user, acc_phone_digits = _extract_handle_username_and_phone(
        account_handle, allow_bare_username=False
    )
    if acc_user and any(cu.lower() == acc_user.lower() for cu in candidate_users):
        return True, "self_account_echo"
    if norm_phone_digits and acc_phone_digits and norm_phone_digits == acc_phone_digits:
        return True, "self_account_echo"

    if any(cu.lower() in INTERNAL_TEAM_USERNAMES for cu in candidate_users):
        return True, "internal_team_member"

    if preloaded_ctx is not None:
        bot_uid = preloaded_ctx.get("bot_uid")
        if bot_uid is not None and clean_peer is not None and clean_peer == bot_uid:
            return True, "colleague_bot_self_echo"
        op_chat_id = preloaded_ctx.get("operator_chat_id")
        if op_chat_id is not None and clean_peer is not None and clean_peer == op_chat_id:
            return True, "operator_chat_self_echo"
        acc_uids = preloaded_ctx.get("acc_uids") or ()
        if clean_peer is not None and clean_peer in acc_uids:
            return True, "crm_connected_account"
        acc_unames = preloaded_ctx.get("acc_unames") or ()
        if any(clean_tg_username_lookup(cu) in acc_unames for cu in candidate_users):
            return True, "crm_connected_account"
        acc_phones = preloaded_ctx.get("acc_phones") or ()
        if norm_phone_digits and norm_phone_digits in acc_phones:
            return True, "crm_connected_account"
        return False, ""

    token, chat_id = resolve_colleague_bot_credentials(conn)
    bot_uid = extract_bot_user_id_from_token(token)
    if bot_uid is not None and clean_peer is not None and clean_peer == bot_uid:
        return True, "colleague_bot_self_echo"
    if chat_id and str(chat_id).strip().lstrip("-").isdigit() and clean_peer is not None:
        try:
            if clean_peer == int(str(chat_id).strip()):
                return True, "operator_chat_self_echo"
        except ValueError:
            pass

    if conn is not None and _table_exists(conn, "accounts"):
        acc_rows = conn.execute(
            "SELECT id, telegram_user_id, telegram_username, phone FROM accounts"
        ).fetchall()
        cand_lower = {cu.lower() for cu in candidate_users}
        for arow in acc_rows:
            a_uid = arow["telegram_user_id"]
            if clean_peer is not None and a_uid is not None and int(a_uid) == clean_peer:
                return True, "crm_connected_account"
            a_uname = str(arow["telegram_username"] or "").strip().lstrip("@").lower()
            if a_uname and a_uname in cand_lower:
                return True, "crm_connected_account"
            a_pdigits = re.sub(r"\D", "", str(arow["phone"] or ""))
            a_norm = a_pdigits[-15:] if len(a_pdigits) >= 7 else ""
            if norm_phone_digits and a_norm and norm_phone_digits == a_norm:
                return True, "crm_connected_account"

    return False, ""


def _check_lead_or_recipient_backing(
    conn,
    *,
    lead_id: int | None,
    peer_id: int | None,
    username: str | None = None,
    lead_handle: str | None = None,
    phone: str | None = None,
    require_backing: bool,
) -> tuple[bool, str]:
    """Verify lead status is open and (when peer/dialog-backed) peer is an actual lead or recipient."""
    if conn is None:
        return True, ""

    clean_peer = int(peer_id) if peer_id is not None else None
    raw_user, raw_u_phone = _extract_handle_username_and_phone(
        username, allow_bare_username=True
    )
    hdl_user, hdl_phone = _extract_handle_username_and_phone(
        lead_handle, allow_bare_username=False
    )
    clean_user = clean_tg_username_lookup(raw_user or hdl_user) or None
    raw_phone_digits = re.sub(r"\D", "", str(phone or ""))
    norm_phone_digits = (
        raw_phone_digits[-15:]
        if len(raw_phone_digits) >= 7
        else (hdl_phone or raw_u_phone or "")
    )
    sql_phone_expr = (
        "substr(replace(replace(replace(replace(replace(phone, '+', ''), ' ', ''), '-', ''), '(', ''), ')', ''), -15)"
    )
    sql_uname_expr = sql_norm_tg_username_expr("username")

    matched_leads = []
    if _table_exists(conn, "leads"):
        if lead_id is not None:
            lrow = conn.execute(
                "SELECT id, status, airtable_status FROM leads WHERE id = ?",
                (int(lead_id),),
            ).fetchone()
            if lrow is not None:
                matched_leads.append(lrow)
        clauses = []
        params: list = []
        if clean_peer is not None:
            clauses.append("telegram_user_id = ?")
            params.append(clean_peer)
        if clean_user:
            clauses.append(f"(username IS NOT NULL AND {sql_uname_expr} = ?)")
            params.append(clean_user)
        if norm_phone_digits:
            clauses.append(f"(phone IS NOT NULL AND {sql_phone_expr} = ?)")
            params.append(norm_phone_digits)
        if clauses:
            seen_ids = {int(r["id"]) for r in matched_leads}
            for r in conn.execute(
                f"SELECT id, status, airtable_status FROM leads WHERE {' OR '.join(clauses)}",
                params,
            ).fetchall():
                if int(r["id"]) not in seen_ids:
                    matched_leads.append(r)
                    seen_ids.add(int(r["id"]))

    if matched_leads:
        if any(is_closed_lead_status(r["status"], r["airtable_status"], won_only=True) for r in matched_leads):
            return False, "closed_won_client"
        if any(
            str(r["status"] or "").strip().lower() in UNQUALIFIED_STATUS_ALIASES
            or str(r["airtable_status"] or "").strip().lower() in UNQUALIFIED_STATUS_ALIASES
            for r in matched_leads
        ):
            return False, "closed_unqualified_lead"
        if all(is_closed_lead_status(r["status"], r["airtable_status"]) for r in matched_leads):
            return False, "closed_lost_lead"
        return True, "open_lead"

    if not require_backing:
        return True, ""

    if _table_exists(conn, "campaign_recipients"):
        rc_clauses = []
        rc_params: list = []
        if clean_peer is not None:
            rc_clauses.append("telegram_user_id = ?")
            rc_params.append(clean_peer)
        if clean_user:
            rc_clauses.append(f"(username IS NOT NULL AND {sql_uname_expr} = ?)")
            rc_params.append(clean_user)
        if norm_phone_digits:
            rc_clauses.append(f"(phone IS NOT NULL AND {sql_phone_expr} = ?)")
            rc_params.append(norm_phone_digits)
        if rc_clauses:
            rec_rows = conn.execute(
                f"""
                SELECT status, current_step, last_sent_at, error_text
                FROM campaign_recipients
                WHERE ({' OR '.join(rc_clauses)})
                """,
                rc_params,
            ).fetchall()
            if any(
                is_recipient_contacted_outreach(
                    r["status"],
                    r["current_step"],
                    r["last_sent_at"],
                    r["error_text"],
                )
                for r in rec_rows
            ):
                return True, "campaign_recipient"

    return False, "non_lead_dialog"

_NOTIFY_INFLIGHT_GUARD = threading.Lock()
_NOTIFY_INFLIGHT_LOCKS: dict[tuple, threading.Lock] = {}


def _get_notify_inflight_lock(
    chat_id: str,
    dialog_id: int | None,
    account_id: int | None,
    peer_id: int | None,
    lead_id: int | None,
) -> threading.Lock:
    if dialog_id is not None:
        key: tuple = ("dlg", str(chat_id), int(dialog_id))
    elif account_id is not None and peer_id is not None:
        key = ("peer", str(chat_id), int(account_id), int(peer_id))
    elif lead_id is not None:
        key = ("lead", str(chat_id), int(lead_id))
    else:
        key = ("global", str(chat_id))
    with _NOTIFY_INFLIGHT_GUARD:
        lock = _NOTIFY_INFLIGHT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _NOTIFY_INFLIGHT_LOCKS[key] = lock
        return lock

SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"
ANSWER_CALLBACK_URL = "https://api.telegram.org/bot{token}/answerCallbackQuery"
EMPTY_TEXT = "На сегодня задач нет."
REJECTED = "Telegram не принял сообщение"
NO_OPERATOR = "Нет BOT_TOKEN или BOT_CHAT_ID"


def _default_urlopen(req, timeout: float = 15):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as exc:
        if not isinstance(getattr(exc, "reason", None), ssl.SSLError):
            raise
    cafile: str | None = None
    try:
        import certifi
        cafile = certifi.where()
    except Exception:
        if os.path.exists("/etc/ssl/cert.pem"):
            cafile = "/etc/ssl/cert.pem"
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    return urllib.request.urlopen(req, timeout=timeout, context=ctx)


def _day(value: str) -> str:
    try:
        return normalize_due(value)[:10]
    except ValueError:
        return (value or "")[:10]


def list_today_schedule_for_digest(conn, now: str | None = None) -> list[dict]:
    if now:
        day = _day(now)
    else:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        rows = conn.execute(
            """
            SELECT
                ce.*,
                l.name AS lead_name,
                l.username AS lead_username
            FROM calendar_events ce
            LEFT JOIN leads l ON l.id = ce.lead_id
            WHERE ce.status = 'scheduled'
            ORDER BY ce.start_at ASC, ce.id ASC
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    items: list[dict] = []
    for raw in rows:
        ce = as_dict(raw)
        start_at = str(ce.get("start_at") or "")
        if _day(start_at) != day:
            continue
        title = str(ce.get("title") or "").strip() or "Созвон"
        items.append(
            {
                "id": int(ce["id"]),
                "calendar_event_id": int(ce["id"]),
                "lead_id": ce.get("lead_id"),
                "lead_name": ce.get("lead_name"),
                "lead_username": ce.get("lead_username"),
                "due_at": start_at,
                "start_at": start_at,
                "end_at": ce.get("end_at"),
                "title": title,
                "text": f"📅 {title}",
                "event_type": ce.get("event_type") or "call",
                "meet_link": ce.get("meet_link"),
                "status": ce.get("status") or "scheduled",
                "kind": "calendar_event",
            }
        )
    return items


def open_today(conn, now: str | None = None) -> list:
    if now:
        day = _day(now)
    else:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rows = list_reminders(conn, scope="open")
    today_reminders = [row for row in rows if _day(row["due_at"]) == day]
    cal_items = list_today_schedule_for_digest(conn, now=now)
    if not cal_items:
        return today_reminders
    return today_reminders + cal_items


def build_digest(rows: list) -> tuple[str, dict | None]:
    if not rows:
        return EMPTY_TEXT, None
    lines = ["Задачи на сегодня:"]
    keyboard = []
    for index, row in enumerate(rows, start=1):
        who = row.get("lead_name") or row.get("lead_username") or "лид"
        clock = ""
        due = row.get("due_at") or ""
        if len(due) >= 16:
            clock = due[11:16]
        line = f"{index}. {row['text']} — {who}"
        if clock:
            line = f"{line} ({clock})"
        lines.append(line)
        if len(keyboard) < 45:
            if row.get("kind") == "calendar_event":
                btns = [{"text": "Сделано", "callback_data": f"cal_done:{row['id']}"}]
                if row.get("lead_id") is not None:
                    btns.append({"text": "К лиду", "callback_data": f"lead:{row['lead_id']}"})
                keyboard.append(btns)
            else:
                keyboard.append(
                    [
                        {"text": "Сделано", "callback_data": f"done:{row['id']}"},
                        {"text": "К лиду", "callback_data": f"lead:{row['lead_id']}"},
                    ]
                )
    return "\n".join(lines), {"inline_keyboard": keyboard}


def resolve_colleague_bot_credentials(conn=None, *, default_chat_id: bool = False) -> tuple[str, str]:
    from app.runtime_config import is_e2e_sandbox

    if is_e2e_sandbox():
        return "", ""
    token = (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("BOT_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if (not token or not chat_id) and conn is not None:
        try:
            with locked_conn(conn):
                rows = dict(
                    conn.execute(
                        "SELECT key, value FROM kv_settings WHERE key IN ('bot_token', 'bot_chat_id')"
                    ).fetchall()
                )
            if not token:
                token = str(rows.get("bot_token") or "").strip()
            if not chat_id:
                chat_id = str(rows.get("bot_chat_id") or "").strip()
        except Exception:
            pass
    return token, chat_id


def _operator(conn=None) -> tuple[str, str]:
    token, chat_id = resolve_colleague_bot_credentials(conn, default_chat_id=False)
    if not token or not chat_id:
        raise ValueError(NO_OPERATOR)
    return token, chat_id


def _accepted(status: int, raw: bytes) -> dict:
    if status != 200:
        raise ValueError(REJECTED)
    try:
        parsed = json.loads((raw or b"{}").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(REJECTED) from exc
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        raise ValueError(REJECTED)
    return parsed


def _post(url: str, payload: dict, opener) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    open_fn = opener or _default_urlopen
    try:
        with open_fn(req, timeout=15) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = getattr(resp, "code", 200)
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read() if exc.fp is not None else b""
        return _accepted(exc.code, raw)
    except urllib.error.URLError as exc:
        raise ValueError(REJECTED) from exc
    return _accepted(status, raw)


def _norm_ts(value: str | None) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    try:
        iso_candidate = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        if len(s) >= 13 and s[10] == " ":
            s = s[:10] + "T" + s[11:]
        for suffix in ("Z", "z", "+00:00", "-00:00"):
            if s.endswith(suffix):
                s = s[: -len(suffix)]
                break
        if "." in s and len(s) >= 19:
            head, _, _ = s.partition(".")
            if len(head) == 19:
                s = head
        return s


def _ensure_column_if_missing(conn, table: str, column: str, ddl: str) -> bool:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if exists is None:
        return False
    have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in have:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        return True
    return False


def ensure_dialog_notify_columns(conn) -> None:
    """Idempotently add read/turn watermark columns to dialogs."""
    if conn is None:
        return
    c1 = _ensure_column_if_missing(conn, "dialogs", "last_read_at", "TEXT")
    c2 = _ensure_column_if_missing(conn, "dialogs", "read_inbox_max_id", "INTEGER DEFAULT 0")
    c3 = _ensure_column_if_missing(conn, "dialogs", "reply_turn_seq", "INTEGER DEFAULT 0")
    c4 = _ensure_column_if_missing(conn, "dialogs", "is_bot", "INTEGER DEFAULT 0")
    if c1 or c2 or c3 or c4:
        conn.commit()


def ensure_bot_reply_notifications_table(conn) -> None:
    if conn is None:
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_reply_notifications (
            bot_message_id INTEGER NOT NULL,
            chat_id TEXT NOT NULL,
            dialog_id INTEGER,
            lead_id INTEGER,
            account_id INTEGER,
            peer_id INTEGER,
            lead_handle TEXT,
            account_handle TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (chat_id, bot_message_id)
        )
        """
    )
    _ensure_column_if_missing(conn, "bot_reply_notifications", "incoming_message_id", "INTEGER")
    _ensure_column_if_missing(conn, "bot_reply_notifications", "incoming_sent_at", "TEXT")
    _ensure_column_if_missing(conn, "bot_reply_notifications", "turn_key", "TEXT")
    _ensure_column_if_missing(conn, "bot_reply_notifications", "turn_seq", "INTEGER")
    _ensure_column_if_missing(conn, "bot_reply_notifications", "last_out_msg_row_id", "INTEGER")
    _ensure_column_if_missing(conn, "bot_reply_notifications", "dialog_last_read_at", "TEXT")
    _ensure_column_if_missing(conn, "bot_reply_notifications", "dialog_read_inbox_max_id", "INTEGER")
    _ensure_column_if_missing(conn, "bot_reply_notifications", "preview_hash", "TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bot_notif_chat_dlg ON bot_reply_notifications(chat_id, dialog_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bot_notif_chat_acc_peer ON bot_reply_notifications(chat_id, account_id, peer_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bot_notif_turn ON bot_reply_notifications(chat_id, turn_key)"
    )


def ensure_bot_reply_drafts_table(conn) -> None:
    if conn is None:
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_reply_drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dialog_id INTEGER NOT NULL,
            lead_id INTEGER,
            variant_index INTEGER NOT NULL,
            mode TEXT NOT NULL,
            draft_text TEXT NOT NULL,
            why_short TEXT,
            matched_qa_ids TEXT,
            created_at TEXT NOT NULL,
            used_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bot_reply_drafts_dialog ON bot_reply_drafts(dialog_id, created_at)"
    )


def save_bot_reply_drafts(
    conn,
    dialog_id: int,
    lead_id: int | None,
    drafts: list[dict],
) -> list[dict]:
    if conn is None or not drafts:
        return []
    ensure_bot_reply_drafts_table(conn)
    now_stamp = utc_now()
    saved: list[dict] = []
    for idx, item in enumerate(drafts, start=1):
        draft_text = str(item.get("draft") or item.get("draft_text") or "").strip()
        if not draft_text:
            continue
        mode = str(item.get("mode") or "draft").strip() or "draft"
        why_short = str(item.get("why_short") or "").strip() or None
        qa_ids_val = item.get("matched_qa_ids")
        if isinstance(qa_ids_val, (list, tuple)):
            qa_ids_json = json.dumps([str(x) for x in qa_ids_val if x], ensure_ascii=False)
        else:
            qa_ids_json = str(qa_ids_val or "[]")
        cur = conn.execute(
            """
            INSERT INTO bot_reply_drafts (
                dialog_id, lead_id, variant_index, mode, draft_text,
                why_short, matched_qa_ids, created_at, used_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                int(dialog_id),
                int(lead_id) if lead_id is not None else None,
                int(idx),
                mode,
                draft_text,
                why_short,
                qa_ids_json,
                now_stamp,
            ),
        )
        saved.append(
            {
                "id": int(cur.lastrowid),
                "dialog_id": int(dialog_id),
                "lead_id": int(lead_id) if lead_id is not None else None,
                "variant_index": int(idx),
                "mode": mode,
                "draft_text": draft_text,
                "why_short": why_short,
                "matched_qa_ids": json.loads(qa_ids_json) if qa_ids_json.startswith("[") else [],
                "created_at": now_stamp,
                "used_at": None,
            }
        )
    conn.commit()
    return saved


def _decode_bot_reply_draft_row(row) -> dict:
    item = as_dict(row)
    raw_qa = item.get("matched_qa_ids")
    if isinstance(raw_qa, str) and raw_qa.strip():
        try:
            item["matched_qa_ids"] = json.loads(raw_qa)
        except ValueError:
            item["matched_qa_ids"] = []
    elif not isinstance(raw_qa, list):
        item["matched_qa_ids"] = []
    return item


def get_bot_reply_draft(conn, draft_id: int) -> dict | None:
    if conn is None:
        return None
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bot_reply_drafts'"
    ).fetchone()
    if exists is None:
        return None
    row = conn.execute(
        "SELECT * FROM bot_reply_drafts WHERE id = ? LIMIT 1",
        (int(draft_id),),
    ).fetchone()
    if row is None:
        return None
    return _decode_bot_reply_draft_row(row)


def list_bot_reply_drafts(conn, dialog_id: int, limit: int = 10) -> list[dict]:
    if conn is None:
        return []
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bot_reply_drafts'"
    ).fetchone()
    if exists is None:
        return []
    safe_limit = max(1, min(50, int(limit or 10)))
    rows = conn.execute(
        "SELECT * FROM bot_reply_drafts WHERE dialog_id = ? ORDER BY id DESC LIMIT ?",
        (int(dialog_id), safe_limit),
    ).fetchall()
    return [_decode_bot_reply_draft_row(row) for row in rows]


def _is_bot_drafts_enabled(include_drafts: bool | None = None) -> bool:
    if include_drafts is not None:
        return bool(include_drafts)
    explicit = os.getenv("BOT_INCLUDE_DRAFTS", "").strip().lower()
    if explicit in ("0", "false", "no", "off"):
        return False
    return bool(
        explicit == "1"
        or os.getenv("BOT_INCLUDE_PREVIEW", "").strip() == "1"
        or os.getenv("CRMTG_VPS_RUNTIME", "").strip() == "1"
    )


def _format_enriched_drafts_block(
    base_text: str,
    saved_drafts: list[dict],
    chat_url: str,
    *,
    max_total_len: int = 3800,
) -> str:
    if len(saved_drafts) < 2:
        return base_text
    d1, d2 = saved_drafts[0], saved_drafts[1]
    why = str(d1.get("why_short") or "").strip()[:120]
    why_line = f"\n↳ {why}" if why else ""
    link_line = f"🔗 Чат с готовым ответом: {chat_url}"

    def _render(t1: str, t2: str) -> str:
        parts = [
            base_text.rstrip(),
            f"💡 Вариант 1:\n{t1}{why_line}",
            f"💡 Вариант 2:\n{t2}",
            link_line,
        ]
        return "\n\n".join(parts)

    t1 = str(d1.get("draft_text") or "").strip()
    t2 = str(d2.get("draft_text") or "").strip()
    rendered = _render(t1, t2)
    if len(rendered) > max_total_len:
        overhead = len(_render("", ""))
        budget = max(240, max_total_len - overhead)
        half = max(100, budget // 2)
        if len(t1) > half:
            t1 = t1[: half - 3].rstrip() + "..."
        if len(t2) > half:
            t2 = t2[: half - 3].rstrip() + "..."
        rendered = _render(t1, t2)
    return rendered


def _resolve_notify_dialog(
    conn,
    *,
    dialog_id: int | None,
    account_id: int | None,
    peer_id: int | None,
    lead_id: int | None,
):
    if conn is None:
        return None
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'dialogs'"
    ).fetchone()
    if exists is None:
        return None
    if dialog_id is not None:
        row = conn.execute(
            "SELECT * FROM dialogs WHERE id = ? AND peer_type = 'user' LIMIT 1",
            (int(dialog_id),),
        ).fetchone()
        if row is not None:
            return row
    if account_id is not None and peer_id is not None:
        row = conn.execute(
            "SELECT * FROM dialogs WHERE account_id = ? AND peer_type = 'user' AND peer_id = ? LIMIT 1",
            (int(account_id), int(peer_id)),
        ).fetchone()
        if row is not None:
            return row
    if account_id is None and peer_id is not None:
        row = conn.execute(
            "SELECT * FROM dialogs WHERE peer_type = 'user' AND peer_id = ? ORDER BY last_message_at DESC, id DESC LIMIT 1",
            (int(peer_id),),
        ).fetchone()
        if row is not None:
            return row
    if lead_id is not None:
        if account_id is not None:
            row = conn.execute(
                "SELECT * FROM dialogs WHERE lead_id = ? AND account_id = ? AND peer_type = 'user' ORDER BY last_message_at DESC, id DESC LIMIT 1",
                (int(lead_id), int(account_id)),
            ).fetchone()
            if row is not None:
                return row
        else:
            row = conn.execute(
                "SELECT * FROM dialogs WHERE lead_id = ? AND peer_type = 'user' ORDER BY last_message_at DESC, id DESC LIMIT 1",
                (int(lead_id),),
            ).fetchone()
            if row is not None:
                return row
    return None


def _dialog_message_state(conn, dialog_id: int | None) -> tuple[object | None, int, str]:
    if conn is None or dialog_id is None:
        return None, 0, ""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
    ).fetchone()
    if exists is None:
        return None, 0, ""
    latest_msg = conn.execute(
        """
        SELECT id, telegram_message_id, direction, sent_at, created_at
        FROM messages
        WHERE dialog_id = ?
        ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC, COALESCE(telegram_message_id, 0) DESC, id DESC
        LIMIT 1
        """,
        (int(dialog_id),),
    ).fetchone()
    latest_out = conn.execute(
        """
        SELECT id, telegram_message_id, sent_at, created_at
        FROM messages
        WHERE dialog_id = ? AND direction = 'out'
        ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC, COALESCE(telegram_message_id, 0) DESC, id DESC
        LIMIT 1
        """,
        (int(dialog_id),),
    ).fetchone()
    out_row_id = int(latest_out["id"]) if latest_out is not None else 0
    out_sent_at = _norm_ts(latest_out["sent_at"]) if latest_out is not None else ""
    return latest_msg, out_row_id, out_sent_at


def _find_prev_reply_notification(
    conn,
    *,
    chat_id: str,
    dialog_id: int | None,
    account_id: int | None,
    peer_id: int | None,
    lead_id: int | None,
    has_dialog: bool,
):
    if dialog_id is not None or (account_id is not None and peer_id is not None):
        return conn.execute(
            """
            SELECT * FROM bot_reply_notifications
            WHERE chat_id = ?
              AND (
                  (? IS NOT NULL AND dialog_id = ?)
                  OR (? IS NOT NULL AND ? IS NOT NULL AND account_id = ? AND peer_id = ?)
              )
            ORDER BY created_at DESC, bot_message_id DESC
            LIMIT 1
            """,
            (
                chat_id,
                dialog_id,
                dialog_id,
                account_id,
                peer_id,
                account_id,
                peer_id,
            ),
        ).fetchone()
    if not has_dialog and lead_id is not None:
        return conn.execute(
            """
            SELECT * FROM bot_reply_notifications
            WHERE chat_id = ? AND dialog_id IS NULL AND lead_id = ?
            ORDER BY created_at DESC, bot_message_id DESC
            LIMIT 1
            """,
            (chat_id, int(lead_id)),
        ).fetchone()
    return None


def _should_skip_reply_notification(
    conn,
    *,
    chat_id: str,
    dlg_row,
    resolved_dialog_id: int | None,
    resolved_lead_id: int | None,
    resolved_account_id: int | None,
    resolved_peer_id: int | None,
    incoming_sent_at: str | None,
    telegram_message_id: int | None,
    allow_read: bool,
    latest_msg,
    latest_out_row_id: int,
    latest_out_sent_at: str,
) -> bool:
    if conn is None:
        return False
    in_ts = _norm_ts(incoming_sent_at)
    turn_seq = int(dlg_row["reply_turn_seq"] or 0) if dlg_row is not None else 0

    if dlg_row is not None:
        # 1) Guard: triggering message & latest dialog state must be incoming (never outgoing)
        if telegram_message_id is not None and resolved_dialog_id is not None and _table_exists(conn, "messages"):
            trig_row = conn.execute(
                "SELECT direction FROM messages WHERE dialog_id = ? AND telegram_message_id = ? LIMIT 1",
                (int(resolved_dialog_id), int(telegram_message_id)),
            ).fetchone()
            if trig_row is not None and str(trig_row["direction"] or "").strip().lower() != "in":
                return True

        # 2) Guard: manager already replied
        if int(dlg_row["last_from_peer"] or 0) == 0:
            return True
        if latest_msg is not None and str(latest_msg["direction"]) == "out":
            out_mid = latest_msg["telegram_message_id"]
            if telegram_message_id is not None and out_mid is not None:
                if int(telegram_message_id) <= int(out_mid):
                    return True
            else:
                out_ts = _norm_ts(latest_msg["sent_at"])
                if not (in_ts and out_ts and in_ts > out_ts and int(dlg_row["last_from_peer"] or 0) == 1):
                    return True

        # 3) Guard: dialog is already read
        if not allow_read and int(dlg_row["unread_count"] or 0) == 0:
            return True
        read_inbox_max_id = int(dlg_row["read_inbox_max_id"] or 0)
        if telegram_message_id is not None and read_inbox_max_id > 0 and int(telegram_message_id) <= read_inbox_max_id:
            return True
        last_read_at = _norm_ts(dlg_row["last_read_at"])
        if last_read_at and not allow_read:
            if telegram_message_id is not None and read_inbox_max_id > 0:
                pass
            elif telegram_message_id is not None:
                if in_ts and in_ts <= last_read_at:
                    return True
            else:
                eff_in_ts = in_ts or _norm_ts(dlg_row["last_message_at"])
                if not eff_in_ts or eff_in_ts <= last_read_at:
                    return True

    # 3) Guard: already notified during this active unreplied turn / for same message
    prev_notif = _find_prev_reply_notification(
        conn,
        chat_id=chat_id,
        dialog_id=resolved_dialog_id,
        account_id=resolved_account_id,
        peer_id=resolved_peer_id,
        lead_id=resolved_lead_id,
        has_dialog=dlg_row is not None,
    )
    if prev_notif is None:
        return False

    if (
        telegram_message_id is not None
        and prev_notif["incoming_message_id"] is not None
        and int(prev_notif["incoming_message_id"]) == int(telegram_message_id)
    ):
        return True

    if dlg_row is None:
        return True

    prev_out_row_id = int(prev_notif["last_out_msg_row_id"] or 0)
    prev_created_ts = _norm_ts(prev_notif["created_at"])
    out_advanced = latest_out_row_id > prev_out_row_id or (
        bool(latest_out_sent_at) and bool(prev_created_ts) and latest_out_sent_at > prev_created_ts
    )
    seq_advanced = prev_notif["turn_seq"] is not None and turn_seq > int(prev_notif["turn_seq"])

    return not (out_advanced or seq_advanced)


def format_lead_reply_notification(
    lead_handle: str,
    account_handle: str,
    preview: str | None = None,
    lead_name: str | None = None,
) -> str:
    clean_lead = str(lead_handle or "").strip() or "unknown"
    clean_acc = str(account_handle or "").strip() or "unknown"
    base = f"You received a response from {clean_lead}\n\nAccount: {clean_acc}"
    clean_preview = str(preview or "").strip()
    if not clean_preview:
        return base
    return (
        f"{base}"
        f"\n💬 {clean_preview}\n\n"
        "↩️ Сделайте Reply на это сообщение, чтобы ответить клиенту прямо из бота."
    )


def _prepare_reply_notification_state(
    conn,
    *,
    chat_id: str,
    resolved_dialog_id: int | None,
    resolved_lead_id: int | None,
    resolved_account_id: int | None,
    resolved_peer_id: int | None,
    incoming_sent_at: str | None,
    telegram_message_id: int | None,
    allow_read: bool,
) -> tuple[bool, dict]:
    if conn is None:
        return True, {
            "dialog_id": resolved_dialog_id,
            "lead_id": resolved_lead_id,
            "account_id": resolved_account_id,
            "peer_id": resolved_peer_id,
            "turn_seq": None,
            "last_out_msg_row_id": None,
            "eff_in_sent": _norm_ts(incoming_sent_at),
            "dialog_last_read_at": None,
            "dialog_read_inbox_max_id": None,
        }
    with locked_conn(conn):
        ensure_bot_reply_notifications_table(conn)
        ensure_dialog_notify_columns(conn)
        dlg_row = _resolve_notify_dialog(
            conn,
            dialog_id=resolved_dialog_id,
            account_id=resolved_account_id,
            peer_id=resolved_peer_id,
            lead_id=resolved_lead_id,
        )
        if dlg_row is not None:
            resolved_dialog_id = int(dlg_row["id"])
            if resolved_account_id is None and dlg_row["account_id"] is not None:
                resolved_account_id = int(dlg_row["account_id"])
            if resolved_peer_id is None and dlg_row["peer_id"] is not None:
                resolved_peer_id = int(dlg_row["peer_id"])
            if resolved_lead_id is None and dlg_row["lead_id"] is not None:
                resolved_lead_id = int(dlg_row["lead_id"])
        latest_msg, latest_out_row_id, latest_out_sent_at = _dialog_message_state(conn, resolved_dialog_id)
        if _should_skip_reply_notification(
            conn,
            chat_id=chat_id,
            dlg_row=dlg_row,
            resolved_dialog_id=resolved_dialog_id,
            resolved_lead_id=resolved_lead_id,
            resolved_account_id=resolved_account_id,
            resolved_peer_id=resolved_peer_id,
            incoming_sent_at=incoming_sent_at,
            telegram_message_id=telegram_message_id,
            allow_read=allow_read,
            latest_msg=latest_msg,
            latest_out_row_id=latest_out_row_id,
            latest_out_sent_at=latest_out_sent_at,
        ):
            return False, {}
        return True, {
            "dialog_id": resolved_dialog_id,
            "lead_id": resolved_lead_id,
            "account_id": resolved_account_id,
            "peer_id": resolved_peer_id,
            "turn_seq": int(dlg_row["reply_turn_seq"] or 0) if dlg_row is not None else None,
            "last_out_msg_row_id": latest_out_row_id if dlg_row is not None else None,
            "eff_in_sent": (
                _norm_ts(incoming_sent_at)
                or (_norm_ts(dlg_row["last_message_at"]) if dlg_row is not None else "")
            ),
            "dialog_last_read_at": (
                (_norm_ts(dlg_row["last_read_at"]) or None) if dlg_row is not None else None
            ),
            "dialog_read_inbox_max_id": (
                int(dlg_row["read_inbox_max_id"] or 0) if dlg_row is not None else None
            ),
        }


def send_lead_reply_notification(
    conn,
    *,
    lead_handle: str,
    account_handle: str,
    preview: str | None = None,
    lead_name: str | None = None,
    dialog_id: int | None = None,
    lead_id: int | None = None,
    account_id: int | None = None,
    peer_id: int | None = None,
    phone: str | None = None,
    direction: str = "in",
    crm_url: str | None = None,
    opener=None,
    incoming_sent_at: str | None = None,
    telegram_message_id: int | None = None,
    allow_read: bool = False,
    include_drafts: bool | None = None,
) -> bool:
    try:
        if os.getenv("DISABLE_BOT_ALERTS", "").strip() == "1":
            return False
        if str(direction or "").strip().lower() != "in":
            return False
        resolved_dialog_id = int(dialog_id) if dialog_id is not None else None
        resolved_lead_id = int(lead_id) if lead_id is not None else None
        resolved_account_id = int(account_id) if account_id is not None else None
        resolved_peer_id = int(peer_id) if peer_id is not None else None
        clean_mid = int(telegram_message_id) if telegram_message_id is not None else None

        with locked_conn(conn):
            token, chat_id = resolve_colleague_bot_credentials(conn)
            if not token or not chat_id:
                return False
            peek_dlg = None
            dlg_is_bot = False
            dlg_username = None
            dlg_phone = str(phone).strip() if phone else None
            if conn is not None:
                peek_dlg = _resolve_notify_dialog(
                    conn,
                    dialog_id=resolved_dialog_id,
                    account_id=resolved_account_id,
                    peer_id=resolved_peer_id,
                    lead_id=resolved_lead_id,
                )
                if peek_dlg is not None:
                    resolved_dialog_id = int(peek_dlg["id"])
                    if resolved_account_id is None and peek_dlg["account_id"] is not None:
                        resolved_account_id = int(peek_dlg["account_id"])
                    if resolved_peer_id is None and peek_dlg["peer_id"] is not None:
                        resolved_peer_id = int(peek_dlg["peer_id"])
                    if resolved_lead_id is None and peek_dlg["lead_id"] is not None:
                        resolved_lead_id = int(peek_dlg["lead_id"])
                    dlg_username = peek_dlg["username"]
                    dlg_phone = peek_dlg["phone"] or dlg_phone
                    if "is_bot" in peek_dlg.keys():
                        dlg_is_bot = bool(peek_dlg["is_bot"])
                if not dlg_phone and resolved_lead_id is not None and _table_exists(conn, "leads"):
                    l_ph = conn.execute(
                        "SELECT phone FROM leads WHERE id = ?",
                        (resolved_lead_id,),
                    ).fetchone()
                    if l_ph is not None and l_ph["phone"]:
                        dlg_phone = str(l_ph["phone"]).strip() or None
                if (
                    resolved_dialog_id is not None
                    and clean_mid is not None
                    and _table_exists(conn, "messages")
                ):
                    msg_row = conn.execute(
                        "SELECT direction FROM messages WHERE dialog_id = ? AND telegram_message_id = ? LIMIT 1",
                        (resolved_dialog_id, clean_mid),
                    ).fetchone()
                    if msg_row is not None and str(msg_row["direction"] or "").strip().lower() != "in":
                        return False

            inelig, _ = is_ineligible_reply_notify_peer(
                conn,
                peer_id=resolved_peer_id,
                username=dlg_username,
                lead_handle=lead_handle,
                phone=dlg_phone,
                account_id=resolved_account_id,
                account_handle=account_handle,
                is_bot=dlg_is_bot,
            )
            if inelig:
                return False

            backed_ok, _ = _check_lead_or_recipient_backing(
                conn,
                lead_id=resolved_lead_id,
                peer_id=resolved_peer_id,
                username=dlg_username,
                lead_handle=lead_handle,
                phone=dlg_phone,
                require_backing=(conn is not None),
            )
            if not backed_ok:
                return False

        inflight_lock = _get_notify_inflight_lock(
            str(chat_id),
            resolved_dialog_id,
            resolved_account_id,
            resolved_peer_id,
            resolved_lead_id,
        )
        with inflight_lock:
            should_send, state = _prepare_reply_notification_state(
                conn,
                chat_id=str(chat_id),
                resolved_dialog_id=resolved_dialog_id,
                resolved_lead_id=resolved_lead_id,
                resolved_account_id=resolved_account_id,
                resolved_peer_id=resolved_peer_id,
                incoming_sent_at=incoming_sent_at,
                telegram_message_id=clean_mid,
                allow_read=bool(allow_read),
            )
            if not should_send:
                return False

            final_dialog_id = state["dialog_id"]
            final_lead_id = state["lead_id"]
            final_account_id = state["account_id"]
            final_peer_id = state["peer_id"]

            text = format_lead_reply_notification(
                lead_handle,
                account_handle,
                preview=preview,
                lead_name=lead_name,
            )
            payload: dict = {"chat_id": chat_id, "text": text}
            base_url = (crm_url or os.getenv("CRM_PUBLIC_URL") or "").strip().rstrip("/")
            drafts_enabled = _is_bot_drafts_enabled(include_drafts)
            saved_drafts: list[dict] = []
            if drafts_enabled and final_dialog_id is not None and conn is not None:
                try:
                    from app.ai_inbox import generate_dual_reply_drafts

                    dual_drafts = generate_dual_reply_drafts(conn, int(final_dialog_id))
                    if dual_drafts:
                        with locked_conn(conn):
                            saved_drafts = save_bot_reply_drafts(
                                conn,
                                int(final_dialog_id),
                                final_lead_id,
                                dual_drafts,
                            )
                except Exception as draft_exc:
                    logger.debug("send_lead_reply_notification dual draft fallback: %s", draft_exc)

            if len(saved_drafts) >= 2 and final_dialog_id is not None:
                d1, d2 = saved_drafts[0], saved_drafts[1]
                effective_base_url = base_url or "https://crm.softugc.com"
                chat_url_1 = f"{effective_base_url}/?dialog_id={final_dialog_id}&draft_id={d1['id']}#inbox"
                chat_url_2 = f"{effective_base_url}/?dialog_id={final_dialog_id}&draft_id={d2['id']}#inbox"
                payload["text"] = _format_enriched_drafts_block(text, saved_drafts, chat_url_1)
                row1: list[dict] = []
                if effective_base_url.startswith(("https://", "http://")):
                    row1.append({"text": "💬 Черновик 1 в чат", "url": chat_url_1})
                    row1.append({"text": "💬 Черновик 2 в чат", "url": chat_url_2})
                row2: list[dict] = [
                    {"text": "✍️ Свой ответ", "callback_data": f"reply_dlg:{final_dialog_id}"},
                    {"text": "🚫 Неквал", "callback_data": f"unqualify_dlg:{final_dialog_id}"},
                ]
                payload["reply_markup"] = {"inline_keyboard": [r for r in (row1, row2) if r]}
            else:
                buttons: list[dict] = []
                row2_unq: list[dict] = []
                if final_dialog_id is not None:
                    buttons.append({"text": "✍️ Ответить", "callback_data": f"reply_dlg:{final_dialog_id}"})
                    row2_unq.append({"text": "🚫 Неквал", "callback_data": f"unqualify_dlg:{final_dialog_id}"})
                elif final_lead_id is not None:
                    buttons.append({"text": "✍️ Ответить", "callback_data": f"reply_lead:{final_lead_id}"})
                    row2_unq.append({"text": "🚫 Неквал", "callback_data": f"unqualify_lead:{final_lead_id}"})
                if base_url.startswith("https://"):
                    buttons.append(
                        {
                            "text": "📱 Открыть CRM",
                            "web_app": {"url": f"{base_url}/?tg_miniapp=1#inbox"},
                        }
                    )
                kb_rows = [r for r in (buttons, row2_unq) if r]
                if kb_rows:
                    payload["reply_markup"] = {"inline_keyboard": kb_rows}

            # HTTP call runs outside SQLite connection lock to avoid blocking DB readers/writers
            parsed = _post(SEND_URL.format(token=token), payload, opener)
            result_obj = parsed.get("result") if isinstance(parsed, dict) else None
            bot_msg_id = result_obj.get("message_id") if isinstance(result_obj, dict) else None
            if conn is not None and bot_msg_id is not None:
                turn_seq = state["turn_seq"]
                last_out_row_id = state["last_out_msg_row_id"]
                eff_in_sent = state["eff_in_sent"]
                if final_dialog_id is not None:
                    turn_key = f"dlg:{final_dialog_id}:seq:{turn_seq or 0}:out:{last_out_row_id or 0}"
                elif final_account_id is not None and final_peer_id is not None:
                    turn_key = f"peer:{final_account_id}:{final_peer_id}"
                elif final_lead_id is not None:
                    turn_key = f"lead:{final_lead_id}"
                else:
                    turn_key = None
                clean_preview = str(preview or "").strip()
                preview_hash = (
                    hashlib.sha256(clean_preview.encode("utf-8")).hexdigest()[:16]
                    if clean_preview
                    else None
                )
                with locked_conn(conn):
                    ensure_bot_reply_notifications_table(conn)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO bot_reply_notifications (
                            bot_message_id, chat_id, dialog_id, lead_id, account_id, peer_id,
                            lead_handle, account_handle, incoming_message_id, incoming_sent_at,
                            turn_key, turn_seq, last_out_msg_row_id, dialog_last_read_at,
                            dialog_read_inbox_max_id, preview_hash, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            int(bot_msg_id),
                            str(chat_id),
                            final_dialog_id,
                            final_lead_id,
                            final_account_id,
                            final_peer_id,
                            str(lead_handle or "").strip() or None,
                            str(account_handle or "").strip() or None,
                            clean_mid,
                            eff_in_sent or None,
                            turn_key,
                            turn_seq,
                            last_out_row_id,
                            state["dialog_last_read_at"],
                            state["dialog_read_inbox_max_id"],
                            preview_hash,
                            utc_now(),
                        ),
                    )
                    conn.commit()
        return True
    except Exception as exc:
        logger.warning("send_lead_reply_notification failed: %s", exc, exc_info=True)
        return False


def send_morning_digest(conn, opener=None, now: str | None = None) -> dict:
    token, chat_id = _operator(conn)
    clean_chat = str(chat_id or "").strip()
    if not clean_chat:
        raise ValueError(NO_OPERATOR)
    rows = open_today(conn, now)
    text, markup = build_digest(rows)
    payload = {"chat_id": clean_chat, "text": text}
    if markup:
        payload["reply_markup"] = markup
    _post(SEND_URL.format(token=token), payload, opener)
    return {"ok": True, "chat_id": clean_chat, "text": text, "count": len(rows)}


def _format_account_status_badge(
    health: str | None,
    status: str | None,
    is_dropped: bool,
) -> str:
    h_low = str(health or "").strip().lower()
    st_low = str(status or "").strip().lower()
    if h_low == "frozen":
        return "❄️ frozen (заморожен)"
    if h_low == "banned":
        return "🚫 banned (забанен)"
    if h_low == "unauthorized":
        return "⚠️ unauthorized (отвалился)"
    if h_low == "offline" or is_dropped:
        label = (
            h_low
            if h_low and h_low not in ("active", "connected")
            else (st_low if st_low and st_low not in ("connected", "active") else "offline")
        )
        return f"⚠️ {label} (отвалился)"
    return "✅ active"


def _fmt_ddmm(iso_date: str) -> str:
    s = str(iso_date or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}.{s[5:7]}"
    return s


def format_outreach_period_report(report: dict, *, title: str | None = None) -> str:
    """Format strictly period-scoped ('1d'/'7d') outreach metrics + unanswered dialogs by account."""
    period = str(report.get("period") or "7d").strip().lower()
    start_date = str(report.get("start_date") or "").strip()
    end_date = str(report.get("end_date") or "").strip()
    header_title = (title or "Отчёт рассылки SoftUGC").strip()
    if period == "1d":
        header = f"📊 {header_title} — За день ({start_date})"
    else:
        header = f"📊 {header_title} — За неделю ({_fmt_ddmm(start_date)} — {_fmt_ddmm(end_date)})"

    metrics = report.get("metrics") if isinstance(report.get("metrics"), dict) else {}
    sent = int(metrics.get("sent") or 0)
    replied = int(metrics.get("replied") or 0)
    reply_rate_pct = metrics.get("reply_rate_pct", 0.0)
    positive = int(metrics.get("positive") or 0)
    positive_pct = metrics.get("positive_pct", 0.0)
    questions = int(metrics.get("questions") or 0)
    questions_pct = metrics.get("questions_pct", 0.0)
    negative = int(metrics.get("negative") or 0)
    negative_pct = metrics.get("negative_pct", 0.0)

    lines: list[str] = [
        header,
        "",
        "📬 Метрики за период:",
        f"• Отправлено: {sent}",
        f"• Ответов: {replied} ({reply_rate_pct}%)",
        (
            f"• Позитив: {positive} ({positive_pct}%) | "
            f"Вопросы: {questions} ({questions_pct}%) | "
            f"Негатив: {negative} ({negative_pct}%)"
        ),
    ]

    daily = report.get("daily_breakdown") if isinstance(report.get("daily_breakdown"), list) else []
    if period == "7d" and daily:
        active_days = [
            d for d in daily
            if isinstance(d, dict) and (int(d.get("sent") or 0) > 0 or int(d.get("replied") or 0) > 0)
        ]
        if active_days:
            day_parts = [
                f"{d.get('label') or _fmt_ddmm(str(d.get('date') or ''))}: "
                f"{int(d.get('sent') or 0)}/{int(d.get('replied') or 0)}"
                for d in active_days
            ]
            lines.append(f"📅 По дням (отпр/отв): {' | '.join(day_parts)}")

    unanswered = report.get("unanswered") if isinstance(report.get("unanswered"), dict) else {}
    u_total = int(unanswered.get("total") or 0)
    u_active = int(unanswered.get("on_active_accounts") or 0)
    u_dropped = int(unanswered.get("on_dropped_accounts") or 0)
    u_frozen = int(unanswered.get("on_frozen_accounts") or 0)
    by_account = unanswered.get("by_account") if isinstance(unanswered.get("by_account"), list) else []

    lines.append("")
    if u_total > 0:
        frozen_note = f", из них заморожены: {u_frozen}" if u_frozen > 0 else ""
        lines.append(
            f"🔥 Неотвеченные диалоги: {u_total} "
            f"(живые акк: {u_active}, заморожены/отвалились: {u_dropped}{frozen_note})"
        )
        # Prioritize frozen/dropped accounts first so TG truncation never hides them
        ordered_accounts = sorted(
            (a for a in by_account if isinstance(a, dict)),
            key=lambda a: (0 if a.get("is_frozen") else (1 if a.get("is_dropped") else 2), -int(a.get("unanswered_count") or 0), str(a.get("handle") or "").lower()),
        )
        for acc in ordered_accounts:
            handle = str(acc.get("handle") or "unknown").strip()
            badge = _format_account_status_badge(
                acc.get("health"), acc.get("status"), bool(acc.get("is_dropped"))
            )
            a_cnt = int(acc.get("unanswered_count") or 0)
            a_pos = int(acc.get("positive_count") or 0)
            a_q = int(acc.get("question_count") or 0)
            a_neg = int(acc.get("negative_count") or 0)
            line = f"• {handle} [{badge}]: {a_cnt} (позитив: {a_pos}, вопросы: {a_q}, негатив: {a_neg})"
            dlgs = acc.get("dialogs") if isinstance(acc.get("dialogs"), list) else []
            if dlgs:
                lead_tags: list[str] = []
                for dlg in dlgs[:3]:
                    if not isinstance(dlg, dict):
                        continue
                    uname = str(dlg.get("username") or "").strip().lstrip("@")
                    label = f"@{uname}" if uname else str(dlg.get("name") or f"#{dlg.get('dialog_id') or '?'}").strip()
                    lead_tags.append(label)
                dlgs_total = int(acc.get("dialogs_total") or len(dlgs))
                extra_cnt = max(0, dlgs_total - len(lead_tags))
                if lead_tags:
                    suffix = f" (+{extra_cnt})" if extra_cnt > 0 else ""
                    line += f" — {', '.join(lead_tags)}{suffix}"
            lines.append(line)
    else:
        lines.append("✅ Неотвеченных диалогов нет")

    dropped_all = report.get("dropped_accounts") if isinstance(report.get("dropped_accounts"), list) else []
    dropped_zero = [
        d for d in dropped_all
        if isinstance(d, dict) and int(d.get("unanswered_count") or 0) == 0
    ]
    if dropped_zero:
        zero_tags = []
        for d in dropped_zero:
            h_low = str(d.get("health") or "").strip().lower()
            st_low = str(d.get("status") or "").strip().lower()
            if d.get("is_frozen") or h_low == "frozen":
                badge = "❄️ frozen"
            elif h_low == "banned":
                badge = "🚫 banned"
            else:
                lbl = (
                    h_low
                    if h_low and h_low not in ("active", "connected")
                    else (st_low if st_low and st_low not in ("connected", "active") else "offline")
                )
                badge = f"⚠️ {lbl}"
            zero_tags.append(f"{d.get('handle') or 'unknown'} [{badge}]")
        lines.append(f"⚠️ Заморожены/отвалились (0 висящих): {', '.join(zero_tags)}")

    text = "\n".join(lines).strip()
    if len(text) > 4090:
        text = text[:4085].rstrip() + "\n…"
    return text


def build_outreach_period_report(
    conn,
    *,
    period: str = "7d",
    now: str | None = None,
    title: str | None = None,
) -> dict:
    """Build strict day/week outreach report dict + Telegram-ready text."""
    from app.analytics import compute_outreach_period_report

    report = compute_outreach_period_report(conn, period=period, now=now)
    text = format_outreach_period_report(report, title=title)
    return {
        "ok": True,
        "period": report["period"],
        "text": text,
        "report": report,
    }


def send_outreach_period_report(
    conn,
    *,
    period: str = "7d",
    opener=None,
    now: str | None = None,
    title: str | None = None,
) -> dict:
    """Send strict day/week outreach report to the configured operator TG bot chat."""
    token, chat_id = _operator(conn)
    clean_chat = str(chat_id or "").strip()
    if not clean_chat:
        raise ValueError(NO_OPERATOR)
    built = build_outreach_period_report(conn, period=period, now=now, title=title)
    payload = {"chat_id": clean_chat, "text": built["text"]}
    _post(SEND_URL.format(token=token), payload, opener)
    return {
        "ok": True,
        "chat_id": clean_chat,
        "period": built["period"],
        "text": built["text"],
        "report": built["report"],
    }


def _store_active_reply_dialog(conn, dialog_id: int, chat_id: str | None = None) -> None:
    now_stamp = utc_now()
    clean_chat = str(chat_id or "").strip()
    keys = ["bot_active_reply_dialog_default"]
    if clean_chat:
        keys.append(f"bot_active_reply_dialog_{clean_chat}")
    else:
        _, resolved_chat = resolve_colleague_bot_credentials(conn)
        if resolved_chat:
            keys.append(f"bot_active_reply_dialog_{resolved_chat}")
    for key in set(keys):
        conn.execute(
            """
            INSERT INTO kv_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(int(dialog_id)), now_stamp),
        )
    conn.commit()


def apply_digest_callback(
    conn,
    data: str,
    chat_id: str | None = None,
    *,
    require_chat_auth: bool = False,
) -> dict:
    # Не шлёт сообщение: ни оператору, ни лиду.
    raw = (data or "").strip()
    action, sep, rest = raw.partition(":")
    if sep != ":" or not rest:
        raise ValueError("Неизвестное действие")
    if action == "done":
        try:
            reminder_id = int(rest)
        except ValueError as exc:
            raise ValueError("Неизвестное действие") from exc
        row = complete_reminder(conn, reminder_id)
        return {
            "ok": True,
            "action": "done",
            "reminder_id": row["id"],
            "lead_id": row["lead_id"],
            "done_at": row["done_at"],
        }
    if action == "cal_done":
        try:
            event_id = int(rest)
        except ValueError as exc:
            raise ValueError("Неизвестное действие") from exc
        found = conn.execute(
            "SELECT * FROM calendar_events WHERE id = ?", (event_id,)
        ).fetchone()
        if found is None:
            raise LookupError("calendar_event")
        now_stamp = utc_now()
        conn.execute(
            "UPDATE calendar_events SET status = 'completed', updated_at = ? WHERE id = ?",
            (now_stamp, event_id),
        )
        conn.commit()
        return {
            "ok": True,
            "action": "cal_done",
            "calendar_event_id": event_id,
            "lead_id": found["lead_id"],
            "done_at": now_stamp,
        }
    if action == "lead":
        try:
            lead_id = int(rest)
        except ValueError as exc:
            raise ValueError("Неизвестное действие") from exc
        found = conn.execute("SELECT id FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if found is None:
            raise LookupError("lead")
        return {"ok": True, "action": "open", "lead_id": lead_id}
    if action == "reply_dlg":
        try:
            dialog_id = int(rest)
        except ValueError as exc:
            raise ValueError("Неизвестное действие") from exc
        found = conn.execute("SELECT id FROM dialogs WHERE id = ?", (dialog_id,)).fetchone()
        if found is None:
            raise LookupError("dialog")
        _store_active_reply_dialog(conn, dialog_id, chat_id=chat_id)
        return {"ok": True, "action": "reply_prompt", "dialog_id": dialog_id}
    if action == "reply_lead":
        try:
            lead_id = int(rest)
        except ValueError as exc:
            raise ValueError("Неизвестное действие") from exc
        dlg_row = conn.execute(
            "SELECT id FROM dialogs WHERE lead_id = ? ORDER BY last_message_at DESC, id DESC LIMIT 1",
            (lead_id,),
        ).fetchone()
        if dlg_row is not None:
            dialog_id = int(dlg_row["id"])
        else:
            from app.inbox import open_dialog_by_lead

            opened = open_dialog_by_lead(conn, lead_id=lead_id)
            dialog_id = int(opened["id"])
        _store_active_reply_dialog(conn, dialog_id, chat_id=chat_id)
        return {"ok": True, "action": "reply_prompt", "dialog_id": dialog_id}
    if action in ("unqualify_dlg", "unqualify_lead"):
        _, expected_chat = resolve_colleague_bot_credentials(conn)
        clean_expected = str(expected_chat or "").strip()
        clean_got = str(chat_id or "").strip()
        if require_chat_auth and not clean_expected:
            return {"ok": False, "error": "unauthorized_chat", "action": action}
        if clean_expected and (
            (require_chat_auth and not clean_got)
            or (clean_got and clean_got != clean_expected)
        ):
            return {"ok": False, "error": "unauthorized_chat", "action": action}
    if action == "unqualify_dlg":
        try:
            dialog_id = int(rest)
        except ValueError as exc:
            raise ValueError("Неизвестное действие") from exc
        dlg_row = conn.execute("SELECT * FROM dialogs WHERE id = ?", (dialog_id,)).fetchone()
        if dlg_row is None:
            raise LookupError("dialog")
        from app.leads import create_lead, update_lead

        dlg_dict = as_dict(dlg_row)
        matched_rows: list = []
        seen_lids: set[int] = set()
        if _table_exists(conn, "leads"):
            if dlg_dict.get("lead_id") is not None:
                l0 = conn.execute(
                    "SELECT id, status, airtable_status FROM leads WHERE id = ?",
                    (int(dlg_dict["lead_id"]),),
                ).fetchone()
                if l0 is not None:
                    matched_rows.append(l0)
                    seen_lids.add(int(l0["id"]))
            clauses: list[str] = []
            params: list = []
            if dlg_dict.get("peer_id") is not None:
                clauses.append("telegram_user_id = ?")
                params.append(int(dlg_dict["peer_id"]))
            clean_u = clean_tg_username_lookup(dlg_dict.get("username"))
            if clean_u:
                clauses.append(f"(username IS NOT NULL AND {sql_norm_tg_username_expr('username')} = ?)")
                params.append(clean_u)
            p_digits = re.sub(r"\D", "", str(dlg_dict.get("phone") or ""))
            if len(p_digits) >= 7:
                sql_phone_expr = (
                    "substr(replace(replace(replace(replace(replace(phone, '+', ''), ' ', ''), '-', ''), '(', ''), ')', ''), -15)"
                )
                clauses.append(f"(phone IS NOT NULL AND {sql_phone_expr} = ?)")
                params.append(p_digits[-15:])
            if clauses:
                for mr in conn.execute(
                    f"SELECT id, status, airtable_status FROM leads WHERE {' OR '.join(clauses)} ORDER BY id",
                    params,
                ).fetchall():
                    mlid = int(mr["id"])
                    if mlid not in seen_lids:
                        matched_rows.append(mr)
                        seen_lids.add(mlid)

        target_lead_id: int | None = None
        if matched_rows:
            target_lead_id = int(matched_rows[0]["id"])
            if all(
                is_closed_lead_status(mr["status"], mr["airtable_status"], won_only=True)
                for mr in matched_rows
            ):
                return {
                    "ok": True,
                    "action": "unqualified_skipped_won",
                    "dialog_id": dialog_id,
                    "lead_id": target_lead_id,
                    "status": str(matched_rows[0]["status"] or "won").strip().lower(),
                }
            for mr in matched_rows:
                mlid = int(mr["id"])
                cur_st = str(mr["status"] or "").strip().lower()
                cur_at = str(mr["airtable_status"] or "").strip().lower()
                if cur_st == "unqualified" and cur_at == "disqualified":
                    continue
                if is_closed_lead_status(cur_st, cur_at, won_only=True):
                    continue
                update_lead(conn, mlid, status="unqualified")
            if dlg_dict.get("lead_id") != target_lead_id:
                conn.execute(
                    "UPDATE dialogs SET lead_id = ?, updated_at = ? WHERE id = ?",
                    (target_lead_id, utc_now(), dialog_id),
                )
                conn.commit()
        else:
            inelig, inelig_reason = is_ineligible_reply_notify_peer(
                conn,
                peer_id=dlg_dict.get("peer_id"),
                username=dlg_dict.get("username"),
                phone=dlg_dict.get("phone"),
                account_id=dlg_dict.get("account_id"),
                is_bot=bool(dlg_dict.get("is_bot")),
            )
            if inelig:
                return {
                    "ok": True,
                    "action": "unqualified_skipped_ineligible",
                    "dialog_id": dialog_id,
                    "lead_id": None,
                    "reason": inelig_reason,
                }
            created = create_lead(
                conn,
                account_id=dlg_dict.get("account_id"),
                telegram_user_id=dlg_dict.get("peer_id"),
                username=dlg_dict.get("username"),
                name=(
                    str(dlg_dict.get("title") or "").strip()
                    or str(dlg_dict.get("username") or "").strip()
                    or f"Диалог #{dialog_id}"
                ),
                phone=dlg_dict.get("phone"),
                status="unqualified",
            )
            target_lead_id = int(created["id"])
            conn.execute(
                "UPDATE dialogs SET lead_id = ?, updated_at = ? WHERE id = ?",
                (target_lead_id, utc_now(), dialog_id),
            )
            conn.commit()

        if _table_exists(conn, "notifications"):
            try:
                conn.execute(
                    "UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE dialog_id = ? AND read_at IS NULL",
                    (utc_now(), dialog_id),
                )
                conn.commit()
            except sqlite3.OperationalError:
                pass
        return {
            "ok": True,
            "action": "unqualified",
            "dialog_id": dialog_id,
            "lead_id": target_lead_id,
            "status": "unqualified",
        }
    if action == "unqualify_lead":
        try:
            lead_id = int(rest)
        except ValueError as exc:
            raise ValueError("Неизвестное действие") from exc
        lrow = conn.execute(
            "SELECT id, status, airtable_status FROM leads WHERE id = ?",
            (lead_id,),
        ).fetchone()
        if lrow is None:
            raise LookupError("lead")
        cur_st = str(lrow["status"] or "").strip().lower()
        cur_at = str(lrow["airtable_status"] or "").strip().lower()
        if is_closed_lead_status(cur_st, cur_at, won_only=True):
            return {
                "ok": True,
                "action": "unqualified_skipped_won",
                "lead_id": lead_id,
                "status": cur_st or "won",
            }
        if not (cur_st == "unqualified" and cur_at == "disqualified"):
            from app.leads import update_lead

            update_lead(conn, lead_id, status="unqualified")
        if _table_exists(conn, "notifications"):
            try:
                conn.execute(
                    "UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE lead_id = ? AND read_at IS NULL",
                    (utc_now(), lead_id),
                )
                conn.commit()
            except sqlite3.OperationalError:
                pass
        return {
            "ok": True,
            "action": "unqualified",
            "lead_id": lead_id,
            "status": "unqualified",
        }
    raise ValueError("Неизвестное действие")


def callback_data_from_update(update: dict) -> str:
    if not isinstance(update, dict):
        raise ValueError("Неизвестное действие")
    query = update.get("callback_query")
    if not isinstance(query, dict):
        raise ValueError("Неизвестное действие")
    data = query.get("data")
    if not isinstance(data, str) or not data.strip():
        raise ValueError("Неизвестное действие")
    return data


def audit_reply_notifications(conn, *, since_hours: int | None = None) -> dict:
    """Audit persisted `bot_reply_notifications` and `leads` for echo/bot/non-lead/closed-client leaks."""
    if conn is None:
        return {
            "ok": True,
            "false_notification_count": 0,
            "bot_username_lead_count": 0,
            "false_notifications": [],
            "bot_username_leads": [],
        }

    cutoff = ""
    if since_hours is not None and since_hours > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=int(since_hours))).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )

    false_notifications: list[dict] = []
    bot_username_leads: list[dict] = []

    with locked_conn(conn):
        has_dialogs = _table_exists(conn, "dialogs")
        if _table_exists(conn, "bot_reply_notifications"):
            rows = conn.execute(
                "SELECT * FROM bot_reply_notifications ORDER BY created_at DESC"
            ).fetchall()
            for r in rows:
                created_norm = _norm_ts(r["created_at"])
                if cutoff and created_norm and created_norm < cutoff:
                    continue
                dlg_row = None
                if has_dialogs and r["dialog_id"] is not None:
                    dlg_row = conn.execute(
                        "SELECT * FROM dialogs WHERE id = ?",
                        (int(r["dialog_id"]),),
                    ).fetchone()
                elif has_dialogs and r["account_id"] is not None and r["peer_id"] is not None:
                    dlg_row = conn.execute(
                        "SELECT * FROM dialogs WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?",
                        (int(r["account_id"]), int(r["peer_id"])),
                    ).fetchone()

                dlg_user = dlg_row["username"] if dlg_row is not None else None
                dlg_phone = dlg_row["phone"] if dlg_row is not None else None
                dlg_lead_id = dlg_row["lead_id"] if dlg_row is not None else None
                dlg_is_bot = (
                    bool(dlg_row["is_bot"])
                    if (dlg_row is not None and "is_bot" in dlg_row.keys())
                    else False
                )

                inelig, reason = is_ineligible_reply_notify_peer(
                    conn,
                    peer_id=r["peer_id"],
                    username=dlg_user,
                    lead_handle=r["lead_handle"],
                    phone=dlg_phone,
                    account_id=r["account_id"],
                    account_handle=r["account_handle"],
                    is_bot=dlg_is_bot,
                )
                if not inelig:
                    eff_lead_id = (
                        int(r["lead_id"])
                        if r["lead_id"] is not None
                        else (int(dlg_lead_id) if dlg_lead_id is not None else None)
                    )
                    eff_peer_id = (
                        int(r["peer_id"])
                        if r["peer_id"] is not None
                        else (int(dlg_row["peer_id"]) if dlg_row is not None and dlg_row["peer_id"] is not None else None)
                    )
                    backed, back_reason = _check_lead_or_recipient_backing(
                        conn,
                        lead_id=eff_lead_id,
                        peer_id=eff_peer_id,
                        username=dlg_user,
                        lead_handle=r["lead_handle"],
                        phone=dlg_phone,
                        require_backing=True,
                    )
                    if not backed:
                        inelig = True
                        reason = back_reason

                if (
                    not inelig
                    and r["dialog_id"] is not None
                    and r["incoming_message_id"] is not None
                    and _table_exists(conn, "messages")
                ):
                    mdir = conn.execute(
                        "SELECT direction FROM messages WHERE dialog_id = ? AND telegram_message_id = ? LIMIT 1",
                        (int(r["dialog_id"]), int(r["incoming_message_id"])),
                    ).fetchone()
                    if mdir is not None and str(mdir["direction"] or "").strip().lower() != "in":
                        inelig = True
                        reason = "outgoing_message_alert"

                if inelig:
                    false_notifications.append(
                        {
                            "chat_id": str(r["chat_id"]),
                            "bot_message_id": int(r["bot_message_id"]),
                            "lead_handle": r["lead_handle"],
                            "account_handle": r["account_handle"],
                            "peer_id": r["peer_id"],
                            "lead_id": r["lead_id"],
                            "created_at": r["created_at"],
                            "reason": reason,
                        }
                    )

            seen_msg_keys: set[tuple[str, int, int]] = set()
            for r in rows:
                created_norm = _norm_ts(r["created_at"])
                if cutoff and created_norm and created_norm < cutoff:
                    continue
                if r["dialog_id"] is None or r["incoming_message_id"] is None:
                    continue
                d_key = (str(r["chat_id"]), int(r["dialog_id"]), int(r["incoming_message_id"]))
                if d_key in seen_msg_keys:
                    false_notifications.append(
                        {
                            "chat_id": str(r["chat_id"]),
                            "bot_message_id": int(r["bot_message_id"]),
                            "lead_handle": r["lead_handle"],
                            "account_handle": r["account_handle"],
                            "peer_id": r["peer_id"],
                            "lead_id": r["lead_id"],
                            "created_at": r["created_at"],
                            "reason": "duplicate_incoming_message_alert",
                        }
                    )
                else:
                    seen_msg_keys.add(d_key)

        if _table_exists(conn, "leads"):
            for lr in conn.execute(
                "SELECT id, name, username, status FROM leads WHERE username IS NOT NULL AND trim(username) != ''"
            ).fetchall():
                if is_bot_or_service_telegram_username(lr["username"]):
                    bot_username_leads.append(
                        {
                            "id": int(lr["id"]),
                            "name": lr["name"],
                            "username": lr["username"],
                            "status": lr["status"],
                        }
                    )

    ok = len(false_notifications) == 0 and len(bot_username_leads) == 0
    return {
        "ok": ok,
        "false_notification_count": len(false_notifications),
        "bot_username_lead_count": len(bot_username_leads),
        "false_notifications": false_notifications,
        "bot_username_leads": bot_username_leads,
    }


def heal_reply_notifications(conn) -> dict:
    """Self-heal persisted false reply notifications and bot-username leads."""
    if conn is None:
        return {
            "purged_notifications": 0,
            "scrubbed_bot_leads": 0,
            "detached_ineligible_dialogs": 0,
        }

    with locked_conn(conn):
        report = audit_reply_notifications(conn)
        purged = 0
        for item in report["false_notifications"]:
            cur = conn.execute(
                "DELETE FROM bot_reply_notifications WHERE chat_id = ? AND bot_message_id = ?",
                (item["chat_id"], int(item["bot_message_id"])),
            )
            purged += max(0, int(cur.rowcount or 0))

        scrubbed = 0
        now_ts = utc_now()
        for bl in report["bot_username_leads"]:
            row = conn.execute(
                "SELECT note, username FROM leads WHERE id = ?",
                (int(bl["id"]),),
            ).fetchone()
            if row is None:
                continue
            old_u = str(row["username"] or "").strip().lstrip("@")
            old_note = str(row["note"] or "").strip()
            prefix = "service-handle" if old_u.lower() == "telegram" else "bot-handle"
            marker = f"[{prefix}: @{old_u}]"
            new_note = old_note
            if old_u and marker.lower() not in old_note.lower():
                new_note = f"{old_note}\n{marker}".strip() if old_note else marker
            conn.execute(
                "UPDATE leads SET username = NULL, note = ?, updated_at = ? WHERE id = ?",
                (new_note or None, now_ts, int(bl["id"])),
            )
            scrubbed += 1

        detached = 0
        if _table_exists(conn, "dialogs"):
            dlg_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()
            }
            has_is_bot = "is_bot" in dlg_cols
            has_phone = "phone" in dlg_cols
            sel_cols = "id, account_id, peer_id, username"
            if has_phone:
                sel_cols += ", phone"
            if has_is_bot:
                sel_cols += ", is_bot"
            for drow in conn.execute(
                f"SELECT {sel_cols} FROM dialogs WHERE lead_id IS NOT NULL"
            ).fetchall():
                inelig, _ = is_ineligible_reply_notify_peer(
                    conn,
                    peer_id=drow["peer_id"],
                    username=drow["username"],
                    phone=drow["phone"] if has_phone else None,
                    account_id=drow["account_id"],
                    is_bot=bool(drow["is_bot"]) if has_is_bot else False,
                )
                if inelig:
                    conn.execute(
                        "UPDATE dialogs SET lead_id = NULL, updated_at = ? WHERE id = ?",
                        (now_ts, int(drow["id"])),
                    )
                    detached += 1

        if purged or scrubbed or detached:
            conn.commit()
    return {
        "purged_notifications": purged,
        "scrubbed_bot_leads": scrubbed,
        "detached_ineligible_dialogs": detached,
    }


def forward_urgent_notification_to_bot(
    conn,
    notif_id: int | None = None,
    *,
    dialog_id: int | None = None,
    lead_id: int | None = None,
    title: str | None = None,
    body: str | None = None,
    kind: str | None = None,
    crm_url: str | None = None,
    opener=None,
) -> dict:
    """Mirror an urgent notification or @mention to the colleague TG bot with Gate C peer guards."""
    try:
        if os.getenv("DISABLE_BOT_ALERTS", "").strip() == "1":
            return {"ok": False, "skipped": "disabled"}

        resolved_notif_id = int(notif_id) if notif_id is not None else None
        resolved_dialog_id = int(dialog_id) if dialog_id is not None else None
        resolved_lead_id = int(lead_id) if lead_id is not None else None
        resolved_title = str(title or "").strip()
        resolved_body = str(body or "").strip()
        resolved_kind = str(kind or "urgent").strip().lower() or "urgent"

        with locked_conn(conn):
            token, chat_id = resolve_colleague_bot_credentials(conn)
            if not token or not chat_id:
                return {"ok": False, "skipped": "no_credentials"}

            if conn is not None and resolved_notif_id is not None and _table_exists(conn, "notifications"):
                nrow = conn.execute(
                    "SELECT * FROM notifications WHERE id = ?",
                    (resolved_notif_id,),
                ).fetchone()
                if nrow is None:
                    return {"ok": False, "skipped": "not_found"}
                if nrow["tg_sent_at"]:
                    return {"ok": False, "skipped": "already_sent"}
                if resolved_dialog_id is None and nrow["dialog_id"] is not None:
                    resolved_dialog_id = int(nrow["dialog_id"])
                if resolved_lead_id is None and nrow["lead_id"] is not None:
                    resolved_lead_id = int(nrow["lead_id"])
                if not resolved_title and nrow["title"]:
                    resolved_title = str(nrow["title"]).strip()
                if not resolved_body and nrow["body"]:
                    resolved_body = str(nrow["body"]).strip()
                if nrow["kind"]:
                    resolved_kind = str(nrow["kind"]).strip().lower() or resolved_kind

            resolved_account_id: int | None = None
            resolved_peer_id: int | None = None
            dlg_username: str | None = None
            dlg_phone: str | None = None
            dlg_is_bot = False

            if conn is not None and (resolved_dialog_id is not None or resolved_lead_id is not None):
                peek_dlg = _resolve_notify_dialog(
                    conn,
                    dialog_id=resolved_dialog_id,
                    account_id=None,
                    peer_id=None,
                    lead_id=resolved_lead_id,
                )
                if peek_dlg is not None:
                    resolved_dialog_id = int(peek_dlg["id"])
                    if peek_dlg["account_id"] is not None:
                        resolved_account_id = int(peek_dlg["account_id"])
                    if peek_dlg["peer_id"] is not None:
                        resolved_peer_id = int(peek_dlg["peer_id"])
                    if resolved_lead_id is None and peek_dlg["lead_id"] is not None:
                        resolved_lead_id = int(peek_dlg["lead_id"])
                    dlg_username = peek_dlg["username"]
                    dlg_phone = peek_dlg["phone"]
                    if "is_bot" in peek_dlg.keys():
                        dlg_is_bot = bool(peek_dlg["is_bot"])

                inelig, reason = is_ineligible_reply_notify_peer(
                    conn,
                    peer_id=resolved_peer_id,
                    username=dlg_username,
                    phone=dlg_phone,
                    account_id=resolved_account_id,
                    is_bot=dlg_is_bot,
                )
                if inelig:
                    return {"ok": False, "skipped": f"ineligible:{reason}"}

                if resolved_kind != "mention":
                    backed_ok, back_reason = _check_lead_or_recipient_backing(
                        conn,
                        lead_id=resolved_lead_id,
                        peer_id=resolved_peer_id,
                        username=dlg_username,
                        phone=dlg_phone,
                        require_backing=True,
                    )
                    if not backed_ok:
                        return {"ok": False, "skipped": f"unbacked:{back_reason}"}

        base_url = (crm_url or os.getenv("CRM_PUBLIC_URL") or "https://crm.softugc.com").strip().rstrip("/")
        if resolved_dialog_id is not None:
            chat_url = f"{base_url}/?dialog_id={resolved_dialog_id}#inbox"
        elif resolved_lead_id is not None:
            chat_url = f"{base_url}/?lead_id={resolved_lead_id}#inbox"
        else:
            chat_url = f"{base_url}/#inbox"

        icon = "🔔" if resolved_kind == "mention" else "🚨"
        header = resolved_title or (
            "Упоминание в заметке SoftUGC" if resolved_kind == "mention" else "Срочное уведомление SoftUGC"
        )
        lines = [f"{icon} {header}"]
        if resolved_body:
            lines.append(resolved_body[:500])
        lines.append(f"Открыть чат: {chat_url}")

        payload: dict = {"chat_id": chat_id, "text": "\n\n".join(lines)}
        buttons: list[dict] = []
        if chat_url.startswith("https://"):
            buttons.append({"text": "💬 Открыть чат в CRM", "url": chat_url})
        if resolved_dialog_id is not None:
            buttons.append({"text": "✍️ Ответить", "callback_data": f"reply_dlg:{resolved_dialog_id}"})
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [buttons]}

        parsed = _post(SEND_URL.format(token=token), payload, opener)
        result_obj = parsed.get("result") if isinstance(parsed, dict) else None
        bot_msg_id = result_obj.get("message_id") if isinstance(result_obj, dict) else None

        if conn is not None and resolved_notif_id is not None and _table_exists(conn, "notifications"):
            with locked_conn(conn):
                conn.execute(
                    "UPDATE notifications SET tg_sent_at = ? WHERE id = ?",
                    (utc_now(), resolved_notif_id),
                )
                conn.commit()

        return {
            "ok": True,
            "notif_id": resolved_notif_id,
            "bot_message_id": bot_msg_id,
            "chat_url": chat_url,
        }
    except Exception as exc:
        logger.warning("forward_urgent_notification_to_bot failed: %s", exc)
        return {"ok": False, "error": str(exc)}


_SLA_INTENT_LABELS: dict[str, str] = {
    "hot_positive": "🔥 Горячий позитивный ответ",
    "pricing_question": "💰 Вопрос по цене",
    "demo_request": "📅 Запрос демо / кейсов",
}


def send_sla_breach_alerts(
    conn,
    *,
    alert_min: int = 15,
    send_fn=None,
    now_utc=None,
    crm_url: str | None = None,
    opener=None,
) -> dict:
    """Dispatch deduplicated TG bot SLA alerts for hot unreplied real-lead dialogs >= alert_min."""
    from app.ai_inbox import _parse_utc_dt, ensure_ai_inbox_columns, find_hot_sla_breaches

    if send_fn is None and os.getenv("DISABLE_BOT_ALERTS", "").strip() == "1":
        return {
            "ok": False,
            "skipped": "disabled",
            "sent": 0,
            "skipped_count": 0,
            "dispatched": [],
            "breaches_total": 0,
        }

    now_dt = _parse_utc_dt(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    assert now_dt is not None
    now_iso = now_dt.isoformat()

    with locked_conn(conn):
        ensure_ai_inbox_columns(conn)
        breaches = find_hot_sla_breaches(
            conn,
            warn_min=int(alert_min),
            alert_min=int(alert_min),
            now_utc=now_dt,
        )
        token, chat_id = ("", "")
        if send_fn is None:
            token, chat_id = resolve_colleague_bot_credentials(conn)
            if not token or not chat_id:
                return {
                    "ok": False,
                    "skipped": "no_credentials",
                    "sent": 0,
                    "skipped_count": len(breaches),
                    "dispatched": [],
                    "breaches_total": len(breaches),
                }

    base_url = (crm_url or os.getenv("CRM_PUBLIC_URL") or "https://crm.softugc.com").strip().rstrip("/")
    sent = 0
    skipped_count = 0
    dispatched: list[dict] = []

    for breach in breaches:
        if not breach.get("alert_due"):
            skipped_count += 1
            continue

        did = int(breach["dialog_id"])
        with locked_conn(conn):
            dlg = conn.execute(
                """
                SELECT id, account_id, peer_id, username, title, phone, lead_id,
                       last_from_peer, last_message_at, last_message_preview,
                       ai_intent, sla_alerted_at,
                       COALESCE(is_bot, 0) AS is_bot
                FROM dialogs
                WHERE id = ?
                """,
                (did,),
            ).fetchone()
            if dlg is None or int(dlg["last_from_peer"] or 0) != 1 or bool(dlg["is_bot"]):
                skipped_count += 1
                continue

            # Gate C anti-echo check: latest message must be incoming ('in')
            if _table_exists(conn, "messages"):
                latest_msg = conn.execute(
                    """
                    SELECT direction FROM messages
                    WHERE dialog_id = ?
                    ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC,
                             COALESCE(telegram_message_id, 0) DESC,
                             id DESC
                    LIMIT 1
                    """,
                    (did,),
                ).fetchone()
                if latest_msg is not None and str(latest_msg["direction"] or "").strip().lower() != "in":
                    skipped_count += 1
                    continue

            # Atomic dedup watermark check
            last_msg_at = str(dlg["last_message_at"] or "")
            if dlg["sla_alerted_at"] and _norm_ts(str(dlg["sla_alerted_at"])) >= _norm_ts(last_msg_at):
                skipped_count += 1
                continue

            # Gate C peer eligibility + real DB lead backing
            inelig, _ = is_ineligible_reply_notify_peer(
                conn,
                peer_id=dlg["peer_id"],
                username=dlg["username"],
                phone=dlg["phone"],
                account_id=dlg["account_id"],
                is_bot=bool(dlg["is_bot"]),
            )
            if inelig:
                skipped_count += 1
                continue

            backed_ok, _ = _check_lead_or_recipient_backing(
                conn,
                lead_id=dlg["lead_id"],
                peer_id=dlg["peer_id"],
                username=dlg["username"],
                phone=dlg["phone"],
                require_backing=True,
            )
            if not backed_ok:
                skipped_count += 1
                continue

        intent_key = str(breach.get("ai_intent") or "hot_positive")
        intent_label = _SLA_INTENT_LABELS.get(intent_key, "🔥 Горячий лид")
        wait_mins = int(round(float(breach.get("sla_wait_minutes") or alert_min)))
        who_parts = [p for p in (breach.get("lead_name") or breach.get("title"), breach.get("company")) if p]
        who_label = " · ".join(who_parts) or (f"@{breach['username']}" if breach.get("username") else f"Диалог #{did}")
        handle_suffix = f" (@{str(breach['username']).lstrip('@')})" if breach.get("username") else ""
        preview = str(breach.get("last_message_preview") or "").strip()[:240]
        chat_url = f"{base_url}/?dialog_id={did}#inbox"
        sla_saved_drafts: list[dict] = []
        if _is_bot_drafts_enabled() and conn is not None:
            try:
                from app.ai_inbox import generate_dual_reply_drafts

                sla_dual = generate_dual_reply_drafts(conn, did)
                if sla_dual:
                    with locked_conn(conn):
                        sla_saved_drafts = save_bot_reply_drafts(
                            conn,
                            did,
                            breach.get("lead_id"),
                            sla_dual,
                        )
            except Exception as sla_draft_exc:
                logger.debug("send_sla_breach_alerts draft generation skipped: %s", sla_draft_exc)

        chat_url_1 = chat_url
        chat_url_2 = chat_url
        if len(sla_saved_drafts) >= 2:
            chat_url_1 = f"{base_url}/?dialog_id={did}&draft_id={sla_saved_drafts[0]['id']}#inbox"
            chat_url_2 = f"{base_url}/?dialog_id={did}&draft_id={sla_saved_drafts[1]['id']}#inbox"
            chat_url = chat_url_1

        lines = [
            f"⏰ SLA {wait_mins} мин без ответа — SoftUGC",
            f"{intent_label}: {who_label}{handle_suffix}",
        ]
        if preview:
            lines.append(f"💬 {preview}")
        lines.append(f"Открыть чат: {chat_url}")
        base_sla_text = "\n\n".join(lines)

        if len(sla_saved_drafts) >= 2:
            base_sla_text = _format_enriched_drafts_block(base_sla_text, sla_saved_drafts, chat_url_1)
            keyboard_rows: list[list[dict]] = []
            if base_url.startswith(("https://", "http://")):
                keyboard_rows.append(
                    [
                        {"text": "💬 Черновик 1 в чат", "url": chat_url_1},
                        {"text": "💬 Черновик 2 в чат", "url": chat_url_2},
                    ]
                )
            keyboard_rows.append(
                [
                    {"text": "✍️ Быстрый ответ", "callback_data": f"reply_dlg:{did}"},
                    {"text": "🚫 Неквал", "callback_data": f"unqualify_dlg:{did}"},
                ]
            )
        else:
            buttons: list[dict] = []
            if chat_url.startswith("https://"):
                buttons.append({"text": "💬 Открыть чат в CRM", "url": chat_url})
            buttons.append({"text": "✍️ Быстрый ответ", "callback_data": f"reply_dlg:{did}"})
            buttons.append({"text": "🚫 Неквал", "callback_data": f"unqualify_dlg:{did}"})
            keyboard_rows = [buttons]

        payload: dict = {
            "chat_id": chat_id or "sla_alert",
            "text": base_sla_text,
            "dialog_id": did,
            "lead_id": breach.get("lead_id"),
            "ai_intent": intent_key,
            "sla_wait_minutes": breach.get("sla_wait_minutes"),
            "reply_markup": {"inline_keyboard": keyboard_rows},
        }

        try:
            if send_fn is not None:
                res = send_fn(payload)
                if res is False:
                    skipped_count += 1
                    continue
            else:
                tg_payload = {
                    "chat_id": chat_id,
                    "text": payload["text"],
                    "reply_markup": payload["reply_markup"],
                }
                _post(SEND_URL.format(token=token), tg_payload, opener)
        except Exception as exc:
            logger.warning("send_sla_breach_alerts dispatch failed for dialog %s: %s", did, exc)
            skipped_count += 1
            continue

        # Mark deduplication watermark >= last_message_at
        alert_mark = now_iso if _norm_ts(now_iso) >= _norm_ts(last_msg_at) else last_msg_at
        with locked_conn(conn):
            conn.execute(
                "UPDATE dialogs SET sla_alerted_at = ? WHERE id = ?",
                (alert_mark, did),
            )
            conn.commit()

        sent += 1
        dispatched.append(
            {
                "dialog_id": did,
                "lead_id": breach.get("lead_id"),
                "ai_intent": intent_key,
                "sla_wait_minutes": breach.get("sla_wait_minutes"),
                "sla_alerted_at": alert_mark,
            }
        )

    return {
        "ok": True,
        "sent": sent,
        "skipped_count": skipped_count,
        "dispatched": dispatched,
        "breaches_total": len(breaches),
    }
