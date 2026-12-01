"""In-house Playwright + Cookies X/Twitter DM Engine (up to 50 DM/day across 1:1 proxied accounts).

Sacred invariants:
- Rule 1: Strictly SoftUGC branding (zero legacy brand tokens).
- Rule 5: `build_x_dm_preview` + `run_x_dm_wave(..., dry_run=True)` default preview gate.
- Anti-ban: Hard <= 15 DM/account/day cap, strict 1:1 unique residential proxy per account in live mode,
  exponential (Poisson) inter-arrival jitter, Global Reply-Stop enforcement.
- Zero fake sends: live Playwright driver fails closed if cookies/proxy/session/composer are invalid.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import random
import re
import sqlite3
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

from app.db import utc_now
from app.events import ensure_events_table, record_lead_event
from app.warmbly_bridge import (
    STOP_AIRTABLE_STATUSES,
    STOP_EVENT_TYPES,
    STOP_LEAD_STATUSES,
    ensure_warmbly_tables,
    global_stop_all_channels_for_lead,
    has_creatoros_brand,
    is_lead_globally_stopped,
)

MAX_X_DM_PER_ACCOUNT_DAY = 15
MAX_X_DM_WAVE_DAY = 50
_ALLOWED_PROXY_SCHEMES = ("socks5://", "socks5h://", "http://", "https://")

_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_X_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/@?([A-Za-z0-9_]{1,15})(?:[/?#]|$)",
    re.IGNORECASE,
)
_X_RESERVED_PATHS = frozenset(
    {
        "home",
        "explore",
        "search",
        "i",
        "intent",
        "share",
        "hashtag",
        "status",
        "settings",
        "notifications",
        "messages",
        "compose",
        "login",
        "signup",
        "tos",
        "privacy",
        "about",
        "help",
        "jobs",
        "download",
        "account",
        "oauth",
        "logout",
    }
)
_GENERIC_GREET_NAMES = frozenset(
    {
        "",
        "contact",
        "info",
        "support",
        "team",
        "admin",
        "sales",
        "hello",
        "hi",
        "hey",
        "founder",
        "ceo",
        "cmo",
        "marketing",
        "official",
        "press",
        "media",
    }
)
_ANTI_NEEDY_RE = re.compile(
    r"(?:just\s+checking\s+in|would\s+love\s+to\s+hop\s+on|no\s+worries\s+if\s+not|is\s+there\s+any\s+chance|doing\s+me\s+dirty)",
    re.IGNORECASE,
)
_CLOSED_LEAD_STATUSES = STOP_LEAD_STATUSES
_CLOSED_AIRTABLE_STATUSES = STOP_AIRTABLE_STATUSES
X_SIDECAR_SESSION_ALERTS_KV_KEY = "wave_c_x_sidecar_session_alerts"
MAX_X_SIDECAR_SESSION_ALERTS = 100
_RE_BEARER_SECRET = re.compile(r"(?i)\bBearer\s+[^\s,\"';)}\]]+")
_RE_URL_CREDS_SECRET = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^:/\s@]+:[^@/\s]+@")


def _redact_x_error_text(
    text: Any,
    *,
    extra_secrets: tuple[str, ...] = (),
    proxy_url: str | None = None,
) -> str:
    """Strip Bearer tokens, URL credentials, and configured secrets from error text."""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    literal_secrets: list[str] = []
    for raw in extra_secrets:
        tok = str(raw or "").strip()
        if len(tok) >= 6:
            literal_secrets.append(tok)
    for env_key in (
        "X_SIDECAR_TOKEN",
        "CRMTG_REPORT_TOKEN",
        "X_NOVNC_PASSWORD",
        "NODEMAVEN_PROXY_PASSWORD",
    ):
        val = str(os.environ.get(env_key) or "").strip()
        if len(val) >= 6:
            literal_secrets.append(val)
    if proxy_url:
        try:
            parsed_proxy = urllib.parse.urlparse(str(proxy_url))
        except ValueError:
            parsed_proxy = None
        if parsed_proxy is not None and parsed_proxy.password:
            raw_pwd = parsed_proxy.password
            unquoted_pwd = urllib.parse.unquote(raw_pwd)
            for cand_pwd in (raw_pwd, unquoted_pwd):
                if len(cand_pwd) >= 6:
                    literal_secrets.append(cand_pwd)
    for secret in literal_secrets:
        cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = _RE_BEARER_SECRET.sub("Bearer [redacted]", cleaned)
    cleaned = _RE_URL_CREDS_SECRET.sub(r"\1[redacted]@", cleaned)
    return cleaned


def _extract_sidecar_error_info(
    parsed_err: Mapping[str, Any],
    *,
    fallback_text: str = "",
) -> tuple[str, str]:
    """Extract (error_kind, detail_text) from flat or FastAPI nested {'detail': {...}} error payloads."""
    raw_detail = parsed_err.get("detail")
    if isinstance(raw_detail, Mapping):
        err_kind = str(
            raw_detail.get("error_kind")
            or raw_detail.get("session_status")
            or raw_detail.get("status")
            or parsed_err.get("error_kind")
            or parsed_err.get("session_status")
            or parsed_err.get("status")
            or ""
        ).strip().lower()
        detail_val = (
            raw_detail.get("detail")
            or raw_detail.get("error")
            or raw_detail.get("message")
            or raw_detail
        )
    else:
        err_kind = str(
            parsed_err.get("error_kind")
            or parsed_err.get("session_status")
            or parsed_err.get("status")
            or ""
        ).strip().lower()
        detail_val = (
            raw_detail
            or parsed_err.get("error")
            or parsed_err.get("message")
            or fallback_text
        )
    return err_kind, str(detail_val or fallback_text)


def _verified_existing_lead_id(
    conn: sqlite3.Connection | None,
    lead_id: int | None,
) -> int | None:
    """Return lead_id only if the row exists in `leads` (prevents FK IntegrityError under PRAGMA foreign_keys=ON)."""
    if conn is None or lead_id is None:
        return None
    if not _table_exists(conn, "leads"):
        return None
    row = conn.execute(
        "SELECT 1 FROM leads WHERE id = ? LIMIT 1",
        (int(lead_id),),
    ).fetchone()
    return int(lead_id) if row is not None else None


def _has_lead_event_for_external_id(
    conn: sqlite3.Connection,
    lead_id: int,
    event_type: str,
    external_id: str | None,
) -> bool:
    if not external_id or not _table_exists(conn, "lead_events"):
        return False
    rows = conn.execute(
        """
        SELECT meta_json FROM lead_events
        WHERE lead_id = ? AND event_type = ?
        ORDER BY id DESC LIMIT 25
        """,
        (int(lead_id), event_type),
    ).fetchall()
    for row in rows:
        raw_meta = row["meta_json"] if isinstance(row, sqlite3.Row) else row[0]
        if not raw_meta:
            continue
        try:
            meta = json.loads(raw_meta)
        except (TypeError, ValueError):
            continue
        if isinstance(meta, Mapping) and str(meta.get("external_id") or "").strip() == external_id:
            return True
    return False


def _record_sent_x_dm_dispatch(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    lead_id: int | None,
    x_handle: str,
    dm_text: str,
    external_id: str | None,
    sent_date: str,
    now: str,
) -> tuple[bool, int, int | None]:
    """Insert a `status='sent'` dispatch or deduplicate by `external_id` (backfilling NULL `lead_id`).

    Returns `(deduped, dispatch_id, effective_lead_id)`.
    """
    safe_lead_id = _verified_existing_lead_id(conn, lead_id)
    if external_id:
        existing = conn.execute(
            """
            SELECT id, lead_id FROM x_dm_dispatches
            WHERE external_id = ? AND status = 'sent'
            ORDER BY id ASC LIMIT 1
            """,
            (external_id,),
        ).fetchone()
        if existing is not None:
            existing_id = int(existing["id"])
            existing_lead_id = existing["lead_id"]
            if existing_lead_id is None and safe_lead_id is not None:
                conn.execute(
                    """
                    UPDATE x_dm_dispatches
                    SET lead_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (safe_lead_id, now, existing_id),
                )
                effective_lead_id: int | None = safe_lead_id
            else:
                effective_lead_id = (
                    int(existing_lead_id) if existing_lead_id is not None else safe_lead_id
                )
            return True, existing_id, effective_lead_id

    cur = conn.execute(
        """
        INSERT INTO x_dm_dispatches (
            account_id, lead_id, x_handle, dm_text, status, external_id, sent_date, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'sent', ?, ?, ?, ?)
        """,
        (account_id, safe_lead_id, x_handle, dm_text, external_id, sent_date, now, now),
    )
    return False, int(cur.lastrowid), safe_lead_id


def _has_active_x_dm_reply_stop(
    conn: sqlite3.Connection,
    *,
    lead_id: int | None,
    x_handle: str,
) -> bool:
    """Check whether an active X DM reply dispatch or `x_dm_replied` global stop already exists."""
    norm_h = x_handle.strip().lstrip("@").lower() if x_handle else ""
    if _table_exists(conn, "x_dm_dispatches"):
        if lead_id is not None:
            row = conn.execute(
                """
                SELECT 1 FROM x_dm_dispatches
                WHERE status = 'replied' AND lead_id = ?
                LIMIT 1
                """,
                (int(lead_id),),
            ).fetchone()
            if row is not None:
                return True
        elif norm_h:
            row = conn.execute(
                """
                SELECT 1 FROM x_dm_dispatches
                WHERE status = 'replied' AND lower(x_handle) = ?
                LIMIT 1
                """,
                (norm_h,),
            ).fetchone()
            if row is not None:
                return True

    if _table_exists(conn, "global_channel_stops"):
        if lead_id is not None:
            row = conn.execute(
                """
                SELECT 1 FROM global_channel_stops
                WHERE reason = 'x_dm_replied' AND lead_id = ?
                LIMIT 1
                """,
                (int(lead_id),),
            ).fetchone()
            if row is not None:
                return True
        elif norm_h:
            row = conn.execute(
                """
                SELECT 1 FROM global_channel_stops
                WHERE reason = 'x_dm_replied' AND lower(COALESCE(x_handle, '')) = ?
                LIMIT 1
                """,
                (norm_h,),
            ).fetchone()
            if row is not None:
                return True
    return False


def _append_x_sidecar_session_alert(
    conn: sqlite3.Connection,
    *,
    event: str,
    account_id: str,
    x_handle: str | None,
    lead_id: int | None,
    detail: str | None,
    now: str,
) -> None:
    """Persist durable session_expired / challenge_blocked alerts into `kv_settings` (last 100 entries)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kv_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = ? LIMIT 1",
        (X_SIDECAR_SESSION_ALERTS_KV_KEY,),
    ).fetchone()
    alerts: list[dict[str, Any]] = []
    if row is not None:
        raw_val = row["value"] if isinstance(row, sqlite3.Row) else row[0]
        try:
            parsed = json.loads(raw_val or "[]")
            if isinstance(parsed, list):
                alerts = [item for item in parsed if isinstance(item, dict)]
        except (TypeError, ValueError):
            alerts = []
    alerts.append(
        {
            "event": event,
            "account_id": account_id,
            "x_handle": x_handle or None,
            "lead_id": lead_id,
            "detail": detail or event,
            "created_at": now,
        }
    )
    trimmed = alerts[-MAX_X_SIDECAR_SESSION_ALERTS:]
    conn.execute(
        """
        INSERT INTO kv_settings (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at = excluded.updated_at
        """,
        (X_SIDECAR_SESSION_ALERTS_KV_KEY, json.dumps(trimmed, ensure_ascii=False), now),
    )


class XDMDriverError(RuntimeError):
    """Raised when live X DM delivery cannot proceed safely (fail-closed)."""


class XDMSessionExpiredError(XDMDriverError):
    """Raised when Maritime x-sidecar reports session_expired or challenge_blocked (0 CAPTCHA bypass)."""


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def ensure_x_dm_tables(conn: sqlite3.Connection) -> None:
    """Create X DM dispatch ledger table idempotently."""
    ensure_events_table(conn)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS x_dm_dispatches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL,
            lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
            x_handle TEXT NOT NULL,
            dm_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending', 'queued', 'sent', 'failed', 'replied', 'stopped', 'dnc')
            ),
            external_id TEXT,
            error_text TEXT,
            sent_date TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_x_dm_acc_date ON x_dm_dispatches(account_id, sent_date, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_x_dm_handle ON x_dm_dispatches(lower(x_handle))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_x_dm_lead ON x_dm_dispatches(lead_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_x_dm_external_id ON x_dm_dispatches(external_id, status)"
    )


def extract_valid_x_handle(raw: Any, *, allow_bare: bool = False) -> str:
    """Extract and validate a clean X/Twitter handle without leading '@'."""
    text = str(raw or "").strip()
    if not text:
        return ""
    m = _X_URL_RE.search(text)
    if m:
        cand = m.group(1).strip()
        if cand.lower() not in _X_RESERVED_PATHS and _X_HANDLE_RE.fullmatch(cand):
            return cand
        return ""
    if text.startswith("@"):
        cand = text[1:].strip()
        if cand.lower() not in _X_RESERVED_PATHS and _X_HANDLE_RE.fullmatch(cand):
            return cand
        return ""
    if allow_bare:
        cand = text.strip().lstrip("@")
        if cand.lower() not in _X_RESERVED_PATHS and _X_HANDLE_RE.fullmatch(cand):
            return cand
    return ""


def _extract_x_handle_from_row(row: Mapping[str, Any]) -> str:
    # Explicit X/Twitter keys allow bare handles
    for key in (
        "x_handle",
        "founder_x",
        "twitter_handle",
        "founder_twitter",
        "x_url",
        "twitter_url",
        "twitter",
    ):
        val = row.get(key)
        if val:
            h = extract_valid_x_handle(val, allow_bare=True)
            if h:
                return h

    # General URL fields require explicit x.com / twitter.com URL
    for key in ("manual_action_url", "url", "social_url"):
        val = row.get(key)
        if val:
            h = extract_valid_x_handle(val, allow_bare=False)
            if h:
                return h

    sec_raw = row.get("secondary_contact_json")
    if sec_raw:
        parsed = sec_raw
        if isinstance(sec_raw, str):
            try:
                parsed = json.loads(sec_raw)
            except Exception:
                parsed = sec_raw
        if isinstance(parsed, Mapping):
            for key in ("x_handle", "founder_x", "x_url", "twitter_url", "twitter"):
                if parsed.get(key):
                    h = extract_valid_x_handle(parsed.get(key), allow_bare=True)
                    if h:
                        return h
            for v in parsed.values():
                if isinstance(v, str):
                    h = extract_valid_x_handle(v, allow_bare=False)
                    if h:
                        return h
        elif isinstance(parsed, str):
            h = extract_valid_x_handle(parsed, allow_bare=False)
            if h:
                return h
    return ""


def _parse_icp(val: Any) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def validate_x_proxy_url(proxy_url: str | None) -> str:
    """Validate residential proxy URL (`socks5://` / `http://` with host & port)."""
    clean = str(proxy_url or "").strip()
    if not clean:
        raise ValueError("Missing required 1:1 proxy_url for X account")
    low = clean.lower()
    if low == "auto" or not low.startswith(_ALLOWED_PROXY_SCHEMES):
        raise ValueError(
            "Invalid X proxy_url: expected socks5://user:pass@host:port or http://user:pass@host:port"
        )
    parsed = urllib.parse.urlparse(clean)
    if not parsed.hostname or parsed.port is None:
        raise ValueError("Invalid X proxy_url: hostname and port are required")
    return clean


def _proxy_identity_key(proxy_url: str) -> str:
    parsed = urllib.parse.urlparse(proxy_url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    user = urllib.parse.unquote(parsed.username or "")
    pwd = urllib.parse.unquote(parsed.password or "")
    if user or pwd:
        return f"{scheme}://{user}:{pwd}@{host}:{port}"
    return f"{scheme}://{host}:{port}"


def compute_poisson_jitter_seconds(
    mean_seconds: float = 180.0,
    *,
    min_seconds: float = 35.0,
    max_seconds: float = 600.0,
    rng: random.Random | None = None,
) -> float:
    """Sample exponential inter-arrival time of a Poisson process, bounded to [min_seconds, max_seconds]."""
    mean = max(1.0, float(mean_seconds or 180.0))
    lo = max(0.0, float(min_seconds))
    hi = max(lo, float(max_seconds))
    gen = rng if rng is not None else random
    u = min(1.0 - 1e-12, max(1e-12, float(gen.random())))
    sample = -mean * math.log(1.0 - u)
    return round(min(hi, max(lo, sample)), 3)


def _is_handle_or_lead_excluded(
    conn: sqlite3.Connection | None,
    *,
    lead_id: int | None,
    x_handle: str,
    email: str = "",
    username: str = "",
) -> tuple[bool, str]:
    stopped, reason = is_lead_globally_stopped(
        conn,
        lead_id=lead_id,
        email=email,
        x_handle=x_handle,
        username=username,
    )
    if stopped:
        return True, reason

    if conn is None:
        return False, ""

    if _table_exists(conn, "x_dm_dispatches"):
        clauses = ["lower(x_handle) = ?"]
        params: list[Any] = [x_handle.lower()]
        if lead_id is not None:
            clauses.append("lead_id = ?")
            params.append(int(lead_id))
        row = conn.execute(
            f"""
            SELECT status FROM x_dm_dispatches
            WHERE ({' OR '.join(clauses)})
              AND status IN ('sent', 'replied', 'stopped', 'dnc')
            LIMIT 1
            """,
            params,
        ).fetchone()
        if row is not None:
            return True, f"x_dm_already_{row['status']}"

    if lead_id is not None and _table_exists(conn, "campaign_recipients"):
        rep = conn.execute(
            "SELECT 1 FROM campaign_recipients WHERE lead_id = ? AND status = 'replied' LIMIT 1",
            (int(lead_id),),
        ).fetchone()
        if rep is not None:
            return True, "campaign_recipient_replied"

    if lead_id is not None and _table_exists(conn, "lead_events"):
        stop_ev_types = sorted(STOP_EVENT_TYPES | {"x_dm_sent"})
        ph = ",".join("?" for _ in stop_ev_types)
        ev = conn.execute(
            f"""
            SELECT event_type FROM lead_events
            WHERE lead_id = ? AND event_type IN ({ph})
            LIMIT 1
            """,
            (int(lead_id), *stop_ev_types),
        ).fetchone()
        if ev is not None:
            return True, f"lead_event:{ev['event_type']}"

    return False, ""


def _read_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file() or path.stat().st_size == 0:
        return []
    out: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
    return out


def load_x_dm_candidates(
    conn: sqlite3.Connection | None,
    state_dir: Path | str | None = None,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Load eligible X DM candidates from `leads` (`social_manual`) + `direct_x_leads.jsonl`.

    Excludes invalid handles, closed/DNC leads, already contacted handles, and Global Reply-Stop leads.
    """
    cap = max(1, int(limit or 50))
    candidates: list[dict[str, Any]] = []
    seen_handles: set[str] = set()

    # 1. SQLite `leads` (social_manual queue)
    if conn is not None and _table_exists(conn, "leads"):
        cols = {row[1] for row in conn.execute("PRAGMA table_info(leads)")}
        sel_cols = [
            c
            for c in (
                "id",
                "name",
                "company",
                "email",
                "username",
                "url",
                "manual_action_url",
                "secondary_contact_json",
                "niche",
                "status",
                "airtable_status",
                "last_contacted",
                "segment",
                "lead_source",
                "note",
                "who_is_summary",
            )
            if c in cols
        ]
        if sel_cols and "segment" in cols:
            rows = conn.execute(
                f"SELECT {', '.join(sel_cols)} FROM leads WHERE segment = 'social_manual' ORDER BY id DESC"
            ).fetchall()
            for row in rows:
                d = {k: row[k] for k in row.keys()}
                st = str(d.get("status") or "").strip().lower()
                at = str(d.get("airtable_status") or "").strip().lower()
                if st in _CLOSED_LEAD_STATUSES or at in _CLOSED_AIRTABLE_STATUSES:
                    continue
                if str(d.get("last_contacted") or "").strip():
                    continue
                handle = _extract_x_handle_from_row(d)
                if not handle:
                    continue
                h_low = handle.lower()
                if h_low in seen_handles:
                    continue
                lead_id = int(d["id"])
                excluded, _ = _is_handle_or_lead_excluded(
                    conn,
                    lead_id=lead_id,
                    x_handle=handle,
                    email=str(d.get("email") or ""),
                    username=str(d.get("username") or ""),
                )
                if excluded:
                    continue
                seen_handles.add(h_low)
                candidates.append(
                    {
                        "lead_id": lead_id,
                        "x_handle": handle,
                        "x_url": f"https://x.com/{handle}",
                        "name": str(d.get("name") or "").strip(),
                        "company": str(d.get("company") or d.get("name") or "").strip(),
                        "website": str(d.get("url") or "").strip(),
                        "email": str(d.get("email") or "").strip(),
                        "category": str(d.get("niche") or "").strip(),
                        "icp_score": 85.0,
                        "source": "social_manual",
                        "pain_signal": str(d.get("who_is_summary") or "").strip(),
                        "creative_fatigue_days": None,
                    }
                )

    # 2. `direct_x_leads.jsonl` in state_dir
    resolved_dir = (
        Path(state_dir)
        if state_dir is not None
        else Path(os.environ.get("LEADGEN_STATE_DIR", "data/leadgen_state"))
    )
    direct_x_path = resolved_dir / "direct_x_leads.jsonl"
    for row in _read_jsonl_rows(direct_x_path):
        if str(row.get("x_dm_sent_at") or "").strip():
            continue
        if bool(row.get("dnc")) or bool(row.get("do_not_contact")) or bool(row.get("unsubscribed")):
            continue
        st = str(row.get("status") or "").strip().lower()
        at = str(row.get("airtable_status") or "").strip().lower()
        if st in _CLOSED_LEAD_STATUSES or at in _CLOSED_AIRTABLE_STATUSES:
            continue
        handle = _extract_x_handle_from_row(row)
        if not handle:
            continue
        h_low = handle.lower()
        if h_low in seen_handles:
            continue

        email = str(row.get("work_email") or row.get("email") or "").strip()
        raw_lid = row.get("lead_id")
        lead_id: int | None = None
        if raw_lid is not None and str(raw_lid).strip() != "":
            try:
                lead_id = int(raw_lid)
            except (TypeError, ValueError):
                lead_id = None
        elif conn is not None and email and _table_exists(conn, "leads"):
            lrow = conn.execute(
                "SELECT id FROM leads WHERE lower(COALESCE(email, '')) = lower(?) LIMIT 1",
                (email,),
            ).fetchone()
            if lrow is not None:
                lead_id = int(lrow["id"])

        excluded, _ = _is_handle_or_lead_excluded(
            conn,
            lead_id=lead_id,
            x_handle=handle,
            email=email,
            username=str(row.get("username") or ""),
        )
        if excluded:
            continue

        seen_handles.add(h_low)
        fatigue_val = row.get("creative_fatigue_days")
        try:
            fatigue_days = int(fatigue_val) if fatigue_val is not None else None
        except (TypeError, ValueError):
            fatigue_days = None

        candidates.append(
            {
                "lead_id": lead_id,
                "x_handle": handle,
                "x_url": f"https://x.com/{handle}",
                "name": str(row.get("founder_name") or row.get("name") or "").strip(),
                "company": str(
                    row.get("company") or row.get("brand") or row.get("name") or ""
                ).strip(),
                "website": str(row.get("website") or row.get("project_url") or "").strip(),
                "email": email,
                "category": str(row.get("category") or row.get("niche") or "").strip(),
                "icp_score": _parse_icp(row.get("icp_score")),
                "source": "direct_x_leads",
                "pain_signal": str(
                    row.get("pain_signal_snippet")
                    or row.get("their_angle")
                    or ""
                ).strip(),
                "creative_fatigue_days": fatigue_days,
            }
        )

    candidates.sort(key=lambda c: (-float(c.get("icp_score") or 0.0), c["x_handle"].lower()))
    return candidates[:cap]


_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
_RU_VERTICAL_MAP: tuple[tuple[str, str], ...] = (
    ("проп", "prop trading"),
    ("биржа", "crypto exchange"),
    ("cex", "crypto exchange"),
    ("крипто", "Web3"),
    ("блокчейн", "Web3"),
    ("финтех", "fintech"),
    ("платеж", "fintech"),
    ("банкинг", "fintech"),
    ("интернет-магазин", "consumer"),
    ("маркетплейс", "consumer"),
    ("бьюти", "beauty"),
    ("косметик", "beauty"),
    ("мобильн", "mobile app"),
    ("приложен", "mobile app"),
    ("нейросет", "consumer AI"),
    ("искусственн", "consumer AI"),
    ("гейминг", "gaming"),
    ("игр", "gaming"),
    ("эдтех", "edtech"),
    ("образован", "edtech"),
    ("онлайн-школ", "edtech"),
    ("e-com", "consumer"),
    ("d2c", "consumer"),
)
_RU_AI_WORD_RE = re.compile(r"(?<![а-яёa-z0-9])ии(?![а-яёa-z0-9])", re.I)


def _normalize_en_vertical(category: str) -> str:
    """Normalize lead category to clean English vertical label (zero Cyrillic leakage)."""
    raw = str(category or "").strip()
    if not raw or has_creatoros_brand(raw):
        return "consumer"
    low = raw.lower()
    if _CYRILLIC_RE.search(raw):
        for needle, mapped in _RU_VERTICAL_MAP:
            if needle in low:
                return mapped
        if _RU_AI_WORD_RE.search(low):
            return "consumer AI"
        return "consumer"
    if len(raw) > 40:
        return "consumer"
    return raw


def _strip_forbidden_dashes(text: str) -> str:
    """Replace em-dashes, en-dashes, and double hyphens cleanly (humanizer pass)."""
    s = re.sub(r"\s*(?:—|–|--+)\s*", ", ", str(text or ""))
    s = re.sub(r"[ \t]+([,.;:!?])", r"\1", s)
    s = re.sub(r"([,;:])\s*,+", r"\1", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def _render_x_dm_copy(candidate: Mapping[str, Any]) -> str:
    """Build humanized SoftUGC peer opener (0 legacy brand, 0 needy, 0 Cyrillic, 0 em/en/double dashes)."""
    raw_name = str(candidate.get("name") or "").strip()
    first = raw_name.split()[0] if raw_name else ""
    greeting = (
        f"Hey {first}"
        if first.lower() not in _GENERIC_GREET_NAMES and first.isascii() and first.isalpha()
        else "Hey"
    )

    brand = _strip_forbidden_dashes(str(candidate.get("company") or "").strip())
    if not brand or has_creatoros_brand(brand) or _CYRILLIC_RE.search(brand):
        brand = "your brand"

    vertical = _strip_forbidden_dashes(_normalize_en_vertical(str(candidate.get("category") or "")))

    fatigue_days = candidate.get("creative_fatigue_days")
    pain_signal = _strip_forbidden_dashes(str(candidate.get("pain_signal") or "").strip())
    if has_creatoros_brand(pain_signal) or _CYRILLIC_RE.search(pain_signal):
        pain_signal = ""

    if isinstance(fatigue_days, int) and fatigue_days >= 21:
        text = (
            f"{greeting}, noticed {brand} has been running the same video ad for {fatigue_days}d. "
            f"Most {vertical} teams we work with at SoftUGC hit a creative volume wall before ad spend caps out. "
            f"Is fresh short-form volume the bottleneck right now, or something else?"
        )
    elif pain_signal:
        snippet = pain_signal[:90].rstrip(" .")
        text = (
            f"{greeting}, saw your note on {snippet} for {brand}. "
            f"We run SoftUGC, AI short-form production on our owned account network with zero shoots, and see this exact gap a lot. "
            f"Is keeping daily reels output consistent the main bottleneck right now, or another lever?"
        )
    else:
        text = (
            f"{greeting}, looked at {brand}'s short-form output. "
            f"Most {vertical} founders we talk to at SoftUGC say scaling daily reels without shoot overhead is the real bottleneck. "
            f"Is that where you're hitting it, or is organic video not a focus rn?"
        )

    if has_creatoros_brand(text):
        raise ValueError("Sacred Rule 1 violation: legacy brand detected in X DM copy")
    if _ANTI_NEEDY_RE.search(text):
        raise ValueError("Anti-Needy guardrail violation in X DM copy")
    if _CYRILLIC_RE.search(text):
        raise ValueError("Language guardrail violation: Cyrillic detected in English X DM copy")
    if any(tok in text for tok in ("—", "–", "--")):
        raise ValueError("Dash guardrail violation: em-dash/en-dash/double-hyphen forbidden in X DM copy")
    return text


def build_x_dm_preview(
    candidates: list[dict[str, Any]],
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Build Rule 5 dry-run preview of up to `limit` real X DM recipients with exact copy."""
    cap = max(1, int(limit or 5))
    previews: list[dict[str, Any]] = []
    for cand in candidates or ():
        handle = _extract_x_handle_from_row(cand)
        if not handle:
            continue
        dm_text = _render_x_dm_copy(cand)
        previews.append(
            {
                "lead_id": cand.get("lead_id"),
                "x_handle": handle,
                "x_url": f"https://x.com/{handle}",
                "company": str(cand.get("company") or "").strip(),
                "name": str(cand.get("name") or "").strip(),
                "icp_score": cand.get("icp_score"),
                "source": str(cand.get("source") or "").strip(),
                "dm_text": dm_text,
                "char_count": len(dm_text),
                "copy_style": "dre_ghost_zero_pitch_softugc",
                "has_legacy_brand": has_creatoros_brand(dm_text),
                "has_needy_language": bool(_ANTI_NEEDY_RE.search(dm_text)),
            }
        )
        if len(previews) >= cap:
            break
    return previews


def _load_cookies_for_account(account: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_cookies = account.get("cookies")
    if isinstance(raw_cookies, list) and raw_cookies:
        return [dict(c) for c in raw_cookies if isinstance(c, Mapping)]
    cookies_path = str(account.get("cookies_path") or "").strip()
    if cookies_path:
        p = Path(cookies_path)
        if p.is_file() and p.stat().st_size > 2:
            parsed = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(parsed, list) and parsed:
                return [dict(c) for c in parsed if isinstance(c, Mapping)]
    return []


def send_x_dm_via_playwright(
    account: Mapping[str, Any],
    candidate: Mapping[str, Any],
    dm_text: str,
    *,
    timeout_ms: int = 25000,
) -> dict[str, Any]:
    """Real Playwright + Cookies X DM driver. Fails closed on missing proxy/cookies/auth/composer."""
    proxy_url = validate_x_proxy_url(account.get("proxy_url"))
    cookies = _load_cookies_for_account(account)
    if not cookies:
        raise XDMDriverError("Missing valid X session cookies; refusing unauthenticated DM send")

    has_auth_cookie = any(
        str(c.get("name") or "").lower() == "auth_token" and str(c.get("value") or "").strip()
        for c in cookies
    )
    if not has_auth_cookie:
        raise XDMDriverError("X cookie jar missing auth_token; refusing fake/unauthenticated send")

    handle = _extract_x_handle_from_row(candidate)
    if not handle:
        raise XDMDriverError("Invalid target X handle")
    if has_creatoros_brand(dm_text):
        raise XDMDriverError("Sacred Rule 1 violation: legacy brand blocked before send")

    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception as exc:
        raise XDMDriverError(f"Playwright is not available for live X DM send: {exc}") from exc

    parsed_proxy = urllib.parse.urlparse(proxy_url)
    pw_proxy: dict[str, str] = {
        "server": f"{parsed_proxy.scheme}://{parsed_proxy.hostname}:{parsed_proxy.port}"
    }
    if parsed_proxy.username:
        pw_proxy["username"] = urllib.parse.unquote(parsed_proxy.username)
    if parsed_proxy.password:
        pw_proxy["password"] = urllib.parse.unquote(parsed_proxy.password)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, proxy=pw_proxy)
        try:
            context = browser.new_context()
            context.add_cookies(cookies)
            page = context.new_page()
            page.set_default_timeout(timeout_ms)
            page.goto(f"https://x.com/{handle}", wait_until="domcontentloaded")
            cur_url = page.url.lower()
            if "/login" in cur_url or "/i/flow/login" in cur_url or "/account/access" in cur_url:
                raise XDMDriverError(f"X session unauthorized or challenged ({page.url})")

            dm_btn = page.locator('[data-testid="sendDMFromProfile"]').first
            if dm_btn.count() == 0:
                raise XDMDriverError(f"Target @{handle} does not accept open DMs")
            dm_btn.click()

            composer = page.locator('[data-testid="dmComposerTextInput"]').first
            composer.wait_for(state="visible", timeout=timeout_ms)
            composer.fill(dm_text)

            send_btn = page.locator('[data-testid="dmComposerSendButton"]').first
            send_btn.wait_for(state="visible", timeout=timeout_ms)
            send_btn.click()
            page.wait_for_timeout(1500)

            return {
                "ok": True,
                "delivered": True,
                "x_handle": handle,
                "message_id": f"xdm:{handle}:{int(time.time() * 1000)}",
            }
        finally:
            browser.close()


def _resolve_x_sidecar_base_url(base_url: str | None = None) -> str:
    raw = str(
        base_url
        if base_url is not None
        else (os.environ.get("X_SIDECAR_URL") or os.environ.get("MARITIME_X_SIDECAR_URL") or "")
    ).strip()
    cleaned = raw.rstrip("/")
    if not cleaned:
        raise XDMDriverError(
            "X_SIDECAR_URL is not configured (deploy/x-sidecar on Maritime VM required for live X DM)"
        )
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise XDMDriverError("X_SIDECAR_URL must be a valid http:// or https:// URL")
    return cleaned


def send_x_dm_via_maritime_sidecar(
    account: Mapping[str, Any],
    candidate: Mapping[str, Any],
    dm_text: str,
    *,
    base_url: str | None = None,
    api_token: str | None = None,
    pre_warm: bool = True,
    http_post_fn: Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]] | None = None,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    """Dispatch an X DM through the headed Maritime x-sidecar (deploy/x-sidecar, Xvfb + noVNC)."""
    resolved_url = _resolve_x_sidecar_base_url(base_url)
    proxy_url = validate_x_proxy_url(account.get("proxy_url"))
    handle = _extract_x_handle_from_row(candidate)
    if not handle:
        raise XDMDriverError("Invalid target X handle")
    if has_creatoros_brand(dm_text):
        raise XDMDriverError("Sacred Rule 1 violation: legacy brand blocked before send")

    account_id = str(
        account.get("id") or account.get("account_id") or account.get("handle") or ""
    ).strip()
    if not account_id:
        raise XDMDriverError("Missing account_id for Maritime x-sidecar dispatch")

    token = str(
        api_token if api_token is not None else (os.environ.get("X_SIDECAR_TOKEN") or "")
    ).strip()
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    raw_lead_id = candidate.get("lead_id")
    lead_id: int | None = None
    if raw_lead_id is not None and str(raw_lead_id).strip() != "":
        try:
            lead_id = int(raw_lead_id)
        except (TypeError, ValueError):
            lead_id = None

    payload: dict[str, Any] = {
        "account_id": account_id,
        "x_handle": handle,
        "lead_id": lead_id,
        "dm_text": dm_text,
        "proxy_url": proxy_url,
        "x_blue": bool(account.get("x_blue", True)),
        "pre_warm": {
            "enabled": bool(pre_warm),
            "like_latest_post": bool(pre_warm),
        },
    }
    endpoint = f"{resolved_url}/v1/dm/send"
    extra_secrets = (token,) if token else ()

    if http_post_fn is not None:
        try:
            resp = http_post_fn(endpoint, payload, headers, float(timeout_sec))
        except XDMSessionExpiredError as exc:
            safe_exc = _redact_x_error_text(
                str(exc), extra_secrets=extra_secrets, proxy_url=proxy_url
            )[:300]
            raise XDMSessionExpiredError(safe_exc) from exc
        except Exception as exc:
            safe_exc = _redact_x_error_text(
                str(exc), extra_secrets=extra_secrets, proxy_url=proxy_url
            )[:300]
            raise XDMDriverError(f"Maritime x-sidecar transport error: {safe_exc}") from exc
    else:
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=float(timeout_sec)) as fh:
                raw_text = fh.read().decode("utf-8", errors="replace")
                resp = json.loads(raw_text) if raw_text.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            parsed_err: dict[str, Any] = {}
            try:
                cand_err = json.loads(err_body) if err_body.strip() else {}
                if isinstance(cand_err, dict):
                    parsed_err = cand_err
            except ValueError:
                parsed_err = {}
            err_kind, raw_detail_text = _extract_sidecar_error_info(
                parsed_err, fallback_text=err_body or str(exc)
            )
            detail = _redact_x_error_text(
                raw_detail_text, extra_secrets=extra_secrets, proxy_url=proxy_url
            )[:300]
            if exc.code == 409 or err_kind in ("session_expired", "challenge_blocked"):
                raise XDMSessionExpiredError(
                    f"Maritime x-sidecar session expired/challenged for {account_id}: {detail}"
                ) from exc
            raise XDMDriverError(f"Maritime x-sidecar HTTP {exc.code}: {detail}") from exc
        except Exception as exc:
            safe_exc = _redact_x_error_text(
                str(exc), extra_secrets=extra_secrets, proxy_url=proxy_url
            )[:300]
            raise XDMDriverError(f"Maritime x-sidecar transport error: {safe_exc}") from exc

    if not isinstance(resp, Mapping):
        raise XDMDriverError("Maritime x-sidecar returned non-object response")
    err_kind, resp_detail_raw = _extract_sidecar_error_info(resp)
    if err_kind in ("session_expired", "challenge_blocked"):
        safe_detail = _redact_x_error_text(
            resp_detail_raw or "re-login via noVNC",
            extra_secrets=extra_secrets,
            proxy_url=proxy_url,
        )[:300]
        raise XDMSessionExpiredError(
            f"Maritime x-sidecar {err_kind} for {account_id}: {safe_detail}"
        )
    if resp.get("ok") is not True or resp.get("delivered") is not True:
        safe_err = _redact_x_error_text(
            resp_detail_raw or "Maritime x-sidecar delivery unconfirmed",
            extra_secrets=extra_secrets,
            proxy_url=proxy_url,
        )[:300]
        raise XDMDriverError(safe_err)
    return {
        "ok": True,
        "delivered": True,
        "x_handle": handle,
        "message_id": str(resp.get("message_id") or f"xsidecar:{handle}:{int(time.time() * 1000)}"),
        "pre_warm_liked": bool(resp.get("pre_warm_liked", False)),
        "transport": "maritime_x_sidecar",
    }


def verify_x_sidecar_report_auth(
    raw_body: bytes,
    *,
    authorization: str | None = None,
    signature: str | None = None,
    expected_token: str | None = None,
) -> tuple[bool, int, str]:
    """Fail-closed auth check for POST /api/x-dm/report (Bearer X_SIDECAR_TOKEN or HMAC-SHA256)."""
    secret = str(
        expected_token if expected_token is not None else (os.environ.get("X_SIDECAR_TOKEN") or "")
    ).strip()
    if not secret:
        return False, 503, "X_SIDECAR_TOKEN is not configured"
    auth = str(authorization or "").strip()
    if auth.lower().startswith("bearer "):
        candidate = auth[7:].strip()
        if candidate and hmac.compare_digest(candidate, secret):
            return True, 200, "bearer_ok"
    sig_raw = str(signature or "").strip()
    if sig_raw:
        sig_hex = sig_raw[7:].strip() if sig_raw.lower().startswith("sha256=") else sig_raw
        expected_hex = hmac.new(secret.encode("utf-8"), raw_body or b"", hashlib.sha256).hexdigest()
        if sig_hex and hmac.compare_digest(sig_hex.lower(), expected_hex.lower()):
            return True, 200, "hmac_ok"
    return False, 401, "Invalid X-Sidecar authentication"


def _resolve_lead_id_for_x_handle(
    conn: sqlite3.Connection,
    handle: str,
) -> int | None:
    """Resolve lead_id for an X handle via recent x_dm_dispatches, falling back to leads."""
    h_low = str(handle or "").strip().lstrip("@").lower()
    if not h_low:
        return None
    if _table_exists(conn, "x_dm_dispatches"):
        drow = conn.execute(
            """
            SELECT lead_id FROM x_dm_dispatches
            WHERE lower(x_handle) = ? AND lead_id IS NOT NULL
            ORDER BY id DESC LIMIT 1
            """,
            (h_low,),
        ).fetchone()
        if drow is not None and drow[0] is not None:
            return int(drow[0])
    if _table_exists(conn, "leads"):
        cols = {row[1] for row in conn.execute("PRAGMA table_info(leads)")}
        candidate_cols = [
            c
            for c in (
                "x_handle",
                "twitter_url",
                "manual_action_url",
                "url",
                "secondary_contact_json",
            )
            if c in cols
        ]
        if candidate_cols:
            like_val = f"%{h_low}%"
            where_sql = " OR ".join(
                f"lower(COALESCE({c}, '')) LIKE ?" for c in candidate_cols
            )
            rows = conn.execute(
                f"SELECT id, {', '.join(candidate_cols)} FROM leads WHERE {where_sql} ORDER BY id DESC LIMIT 50",
                [like_val] * len(candidate_cols),
            ).fetchall()
            for r in rows:
                rd = {k: r[k] for k in r.keys()}
                matched = _extract_x_handle_from_row(rd)
                if matched and matched.lower() == h_low:
                    return int(r["id"])
    return None


def record_x_dm_sidecar_report(
    conn: sqlite3.Connection,
    payload: Mapping[str, Any],
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Persist an outcome reported back by the external Maritime x-sidecar (sent/replied/failed/session_expired)."""
    ensure_x_dm_tables(conn)
    now = now_iso or utc_now()
    today = _today_utc()
    event = str(payload.get("event") or payload.get("status") or "").strip().lower()
    if event not in ("sent", "replied", "failed", "session_expired", "challenge_blocked"):
        raise ValueError(f"Unsupported x-sidecar event: {event!r}")

    account_id = str(payload.get("account_id") or "").strip() or "x_sidecar"
    handle = extract_valid_x_handle(payload.get("x_handle") or "", allow_bare=True)
    if not handle and event not in ("session_expired", "challenge_blocked"):
        raise ValueError("Valid x_handle is required for x-sidecar report")

    lead_id_raw = payload.get("lead_id")
    try:
        lead_id = int(lead_id_raw) if lead_id_raw is not None and str(lead_id_raw).strip() != "" else None
    except (TypeError, ValueError):
        lead_id = None

    if lead_id is not None:
        lead_id = _verified_existing_lead_id(conn, lead_id)

    if event == "replied" and lead_id is None and handle:
        lead_id = _verified_existing_lead_id(conn, _resolve_lead_id_for_x_handle(conn, handle))

    dm_text = str(payload.get("dm_text") or payload.get("snippet") or "").strip()
    ext_id = str(payload.get("message_id") or payload.get("external_id") or "").strip() or None
    err_detail = _redact_x_error_text(str(payload.get("error") or payload.get("detail") or "").strip())

    db_status = (
        "sent"
        if event == "sent"
        else "replied"
        if event == "replied"
        else "failed"
    )
    err_text = (
        f"{event}: {err_detail}"[:500]
        if event in ("session_expired", "challenge_blocked")
        else (err_detail[:500] if err_detail else None)
    )

    if event == "replied":
        norm_h = handle.strip().lstrip("@").lower() if handle else ""
        if _has_active_x_dm_reply_stop(conn, lead_id=lead_id, x_handle=handle):
            return {
                "ok": True,
                "deduped": True,
                "event": event,
                "account_id": account_id,
                "x_handle": handle or None,
                "lead_id": lead_id,
                "global_stop": {
                    "ok": True,
                    "deduped": True,
                    "lead_id": lead_id,
                    "x_handle": norm_h or None,
                    "reason": "x_dm_replied",
                    "source_channel": "x_dm",
                },
            }

    if event == "sent":
        sent_deduped, _disp_id, lead_id = _record_sent_x_dm_dispatch(
            conn,
            account_id=account_id,
            lead_id=lead_id,
            x_handle=handle,
            dm_text=dm_text,
            external_id=ext_id,
            sent_date=today,
            now=now,
        )
        if lead_id is not None and not _has_lead_event_for_external_id(
            conn, lead_id, "x_dm_sent", ext_id
        ):
            record_lead_event(
                conn,
                lead_id,
                "x_dm_sent",
                f"Maritime x-sidecar [sent] @{handle or account_id}",
                {
                    "account_id": account_id,
                    "x_handle": handle or None,
                    "external_id": ext_id,
                    "event": event,
                    "error": err_text,
                    "channel": "x_dm",
                    "transport": "maritime_x_sidecar",
                    "pre_warm_liked": bool(payload.get("pre_warm_liked", False)),
                },
                created_at=now,
                commit=False,
            )
        conn.commit()
        sent_res: dict[str, Any] = {
            "ok": True,
            "event": event,
            "account_id": account_id,
            "x_handle": handle or None,
            "lead_id": lead_id,
            "global_stop": None,
        }
        if sent_deduped:
            sent_res["deduped"] = True
        return sent_res

    if handle:
        conn.execute(
            """
            INSERT INTO x_dm_dispatches (
                account_id, lead_id, x_handle, dm_text, status, external_id, error_text, sent_date, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (account_id, lead_id, handle, dm_text, db_status, ext_id, err_text, today, now, now),
        )

    global_stop_res: dict[str, Any] | None = None
    alert_persisted = False
    if event == "replied":
        norm_h = handle.strip().lstrip("@").lower() if handle else ""
        if lead_id is not None:
            global_stop_res = global_stop_all_channels_for_lead(
                conn,
                lead_id,
                reason="x_dm_replied",
                source_channel="x_dm",
                extra_meta={"x_handle": handle or None, "account_id": account_id},
            )
            if norm_h:
                # Ensure handle-level stop & queued dispatches are also covered even if leads row lacked x_handle URL
                conn.execute(
                    """
                    UPDATE global_channel_stops
                    SET x_handle = ?
                    WHERE id = (
                        SELECT MAX(id) FROM global_channel_stops
                        WHERE lead_id = ? AND source_channel = 'x_dm' AND reason = 'x_dm_replied'
                          AND (x_handle IS NULL OR x_handle = '')
                    )
                    """,
                    (norm_h, lead_id),
                )
                conn.execute(
                    """
                    UPDATE x_dm_dispatches
                    SET status = 'stopped', error_text = ?, updated_at = ?
                    WHERE lower(x_handle) = ? AND status IN ('pending', 'queued')
                    """,
                    ("global_stop:x_dm:x_dm_replied", now, norm_h),
                )
        else:
            ensure_warmbly_tables(conn)
            stopped_x_rows = 0
            if norm_h:
                cur_x = conn.execute(
                    """
                    UPDATE x_dm_dispatches
                    SET status = 'stopped', error_text = ?, updated_at = ?
                    WHERE lower(x_handle) = ? AND status IN ('pending', 'queued')
                    """,
                    ("global_stop:x_dm:x_dm_replied", now, norm_h),
                )
                stopped_x_rows = int(cur_x.rowcount or 0)
                conn.execute(
                    """
                    INSERT INTO global_channel_stops (
                        lead_id, email, username, phone, x_handle, source_channel, reason, created_at
                    ) VALUES (NULL, NULL, NULL, NULL, ?, 'x_dm', 'x_dm_replied', ?)
                    """,
                    (norm_h, now),
                )
            global_stop_res = {
                "ok": True,
                "lead_id": None,
                "lead_found": False,
                "x_handle": norm_h or None,
                "reason": "x_dm_replied",
                "source_channel": "x_dm",
                "stopped_x_rows": stopped_x_rows,
                "stopped_channels": ["x_dm"] if stopped_x_rows > 0 else [],
            }
    else:
        if event in ("session_expired", "challenge_blocked"):
            _append_x_sidecar_session_alert(
                conn,
                event=event,
                account_id=account_id,
                x_handle=handle or None,
                lead_id=lead_id,
                detail=err_text,
                now=now,
            )
            alert_persisted = True
        if lead_id is not None:
            ev_type = (
                "x_dm_session_expired"
                if event in ("session_expired", "challenge_blocked")
                else "x_dm_failed"
            )
            record_lead_event(
                conn,
                lead_id,
                ev_type,
                f"Maritime x-sidecar [{event}] @{handle or account_id}",
                {
                    "account_id": account_id,
                    "x_handle": handle or None,
                    "external_id": ext_id,
                    "event": event,
                    "error": err_text,
                    "pre_warm_liked": bool(payload.get("pre_warm_liked", False)),
                },
                created_at=now,
                commit=False,
            )
    conn.commit()
    res_payload: dict[str, Any] = {
        "ok": True,
        "event": event,
        "account_id": account_id,
        "x_handle": handle or None,
        "lead_id": lead_id,
        "global_stop": global_stop_res,
    }
    if alert_persisted:
        res_payload["alert_persisted"] = True
    return res_payload


def _count_account_sent_today(
    conn: sqlite3.Connection | None,
    account_key: str,
    today_str: str,
) -> int:
    if conn is None or not _table_exists(conn, "x_dm_dispatches"):
        return 0
    row = conn.execute(
        """
        SELECT COUNT(*) FROM x_dm_dispatches
        WHERE account_id = ? AND sent_date = ? AND status = 'sent'
        """,
        (account_key, today_str),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _count_wave_sent_today(
    conn: sqlite3.Connection | None,
    today_str: str,
) -> int:
    if conn is None or not _table_exists(conn, "x_dm_dispatches"):
        return 0
    row = conn.execute(
        """
        SELECT COUNT(*) FROM x_dm_dispatches
        WHERE sent_date = ? AND status = 'sent'
        """,
        (today_str,),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def run_x_dm_wave(
    conn: sqlite3.Connection | None,
    accounts: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    *,
    dry_run: bool = True,
    max_per_account_day: int = MAX_X_DM_PER_ACCOUNT_DAY,
    send_fn: Callable[[dict[str, Any], dict[str, Any], str], dict[str, Any]] | None = None,
    daily_wave_cap: int = MAX_X_DM_WAVE_DAY,
    mean_interval_sec: float = 180.0,
    sleep_fn: Callable[[float], Any] | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Execute or dry-run an X DM outreach wave with <= 15 DM/account/day, 1:1 proxy & Poisson jitter."""
    if conn is not None and not dry_run:
        ensure_x_dm_tables(conn)

    today = _today_utc()
    hard_per_acc_cap = min(max(1, int(max_per_account_day)), MAX_X_DM_PER_ACCOUNT_DAY)
    hard_wave_cap = min(max(1, int(daily_wave_cap)), MAX_X_DM_WAVE_DAY)

    # Validate accounts: 1:1 unique proxy required in live mode (and reported in dry_run)
    valid_accounts: list[dict[str, Any]] = []
    skipped_accounts: list[dict[str, Any]] = []
    seen_proxies: dict[str, str] = {}

    for idx, raw_acc in enumerate(accounts or ()):
        acc = dict(raw_acc or {})
        acc_id = str(acc.get("id") or acc.get("account_id") or acc.get("handle") or f"x_acc_{idx + 1}").strip()
        proxy_raw = acc.get("proxy_url")
        proxy_ok = False
        proxy_err = ""
        validated_proxy = ""
        try:
            validated_proxy = validate_x_proxy_url(proxy_raw)
            pkey = _proxy_identity_key(validated_proxy)
            if pkey in seen_proxies:
                proxy_err = f"duplicate_proxy_not_1to1 (shared with {seen_proxies[pkey]})"
            else:
                seen_proxies[pkey] = acc_id
                proxy_ok = True
        except ValueError as exc:
            proxy_err = str(exc)

        if not proxy_ok:
            skipped_accounts.append({"account_id": acc_id, "reason": proxy_err})
            if not dry_run:
                continue
            # In dry_run, still do not schedule accounts without a valid 1:1 proxy so preview matches live reality
            continue

        already_sent = max(
            int(acc.get("sent_today") or 0),
            _count_account_sent_today(conn, acc_id, today),
        )
        remaining = max(0, hard_per_acc_cap - already_sent)
        valid_accounts.append(
            {
                **acc,
                "_account_key": acc_id,
                "proxy_url": validated_proxy,
                "_already_sent_today": already_sent,
                "_remaining_today": remaining,
                "_sent_in_wave": 0,
            }
        )

    db_wave_sent_today = _count_wave_sent_today(conn, today)
    wave_already_sent = max(
        db_wave_sent_today,
        sum(int(a["_already_sent_today"]) for a in valid_accounts),
    )
    remaining_wave_today = max(0, hard_wave_cap - wave_already_sent)

    result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "max_per_account_day": hard_per_acc_cap,
        "daily_wave_cap": hard_wave_cap,
        "wave_sent_today_before": wave_already_sent,
        "eligible_accounts": len(valid_accounts),
        "skipped_accounts": skipped_accounts,
        "planned": 0,
        "sent": 0,
        "failed": 0,
        "skipped_cap": 0,
        "skipped_stopped": 0,
        "skipped_invalid": 0,
        "preview": [],
        "plan": [],
        "jitter_delays_sec": [],
        "per_account_counts": {a["_account_key"]: 0 for a in valid_accounts},
        "errors": [],
    }

    if not valid_accounts:
        if not dry_run:
            result["ok"] = False
            result["errors"].append("No eligible X accounts with valid unique 1:1 proxy_url")
        return result

    # Filter candidates & build round-robin plan respecting <= 15/account/day and <= 50/day persisted wave cap
    plan: list[dict[str, Any]] = []
    seen_handles: set[str] = set()
    rr_cursor = 0

    for raw_cand in candidates or ():
        cand = dict(raw_cand or {})
        handle = _extract_x_handle_from_row(cand)
        if not handle or handle.lower() in seen_handles:
            result["skipped_invalid"] += 1
            continue

        lead_id_raw = cand.get("lead_id")
        try:
            lead_id = int(lead_id_raw) if lead_id_raw is not None and str(lead_id_raw).strip() != "" else None
        except (TypeError, ValueError):
            lead_id = None

        cand_status = str(cand.get("status") or "").strip().lower()
        cand_at_status = str(cand.get("airtable_status") or "").strip().lower()
        if (
            bool(cand.get("dnc"))
            or bool(cand.get("do_not_contact"))
            or bool(cand.get("unsubscribed"))
            or cand_status in _CLOSED_LEAD_STATUSES
            or cand_at_status in _CLOSED_AIRTABLE_STATUSES
        ):
            result["skipped_stopped"] += 1
            continue

        excluded, stop_reason = _is_handle_or_lead_excluded(
            conn,
            lead_id=lead_id,
            x_handle=handle,
            email=str(cand.get("email") or ""),
            username=str(cand.get("username") or ""),
        )
        if excluded:
            result["skipped_stopped"] += 1
            continue

        if len(plan) >= remaining_wave_today:
            result["skipped_cap"] += 1
            continue

        # Round-robin pick next account with remaining daily capacity
        chosen_acc = None
        for offset in range(len(valid_accounts)):
            cand_acc = valid_accounts[(rr_cursor + offset) % len(valid_accounts)]
            if cand_acc["_remaining_today"] > 0:
                chosen_acc = cand_acc
                rr_cursor = (rr_cursor + offset + 1) % len(valid_accounts)
                break
        if chosen_acc is None:
            result["skipped_cap"] += 1
            continue

        try:
            dm_text = _render_x_dm_copy(cand)
        except ValueError as exc:
            result["skipped_invalid"] += 1
            result["errors"].append(str(exc))
            continue

        seen_handles.add(handle.lower())
        chosen_acc["_remaining_today"] -= 1
        jitter_s = (
            compute_poisson_jitter_seconds(mean_seconds=mean_interval_sec, rng=rng)
            if len(plan) > 0
            else 0.0
        )
        if jitter_s > 0:
            result["jitter_delays_sec"].append(jitter_s)

        plan.append(
            {
                "account": chosen_acc,
                "account_id": chosen_acc["_account_key"],
                "proxy_url": chosen_acc["proxy_url"],
                "candidate": cand,
                "lead_id": lead_id,
                "x_handle": handle,
                "dm_text": dm_text,
                "jitter_sec": jitter_s,
            }
        )

    result["planned"] = len(plan)
    result["preview"] = [
        {
            "account_id": item["account_id"],
            "lead_id": item["lead_id"],
            "x_handle": item["x_handle"],
            "x_url": f"https://x.com/{item['x_handle']}",
            "dm_text": item["dm_text"],
            "jitter_sec": item["jitter_sec"],
        }
        for item in plan[:5]
    ]
    result["plan"] = [
        {
            "account_id": item["account_id"],
            "lead_id": item["lead_id"],
            "x_handle": item["x_handle"],
            "jitter_sec": item["jitter_sec"],
        }
        for item in plan
    ]

    if dry_run:
        return result

    def _disabled_local_driver(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise XDMDriverError(
            "Local headless Playwright for X DM is disabled by default; "
            "configure X_SIDECAR_URL (deploy/x-sidecar on Maritime VM) "
            "or set CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT=1"
        )

    if send_fn is not None:
        driver = send_fn
    elif (os.environ.get("X_SIDECAR_URL") or os.environ.get("MARITIME_X_SIDECAR_URL") or "").strip():
        driver = send_x_dm_via_maritime_sidecar
    elif os.environ.get("CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT", "").strip() == "1":
        driver = send_x_dm_via_playwright
    else:
        driver = _disabled_local_driver

    no_jitter_env = os.environ.get("CRMTG_FORCE_NO_JITTER") == "1"
    expired_accounts: set[str] = set()
    result["session_expired_accounts"] = []
    result["skipped_session_expired"] = 0

    for item in plan:
        if item["account_id"] in expired_accounts:
            result["skipped_session_expired"] += 1
            continue

        if item["jitter_sec"] > 0:
            if sleep_fn is not None:
                sleep_fn(item["jitter_sec"])
            elif not no_jitter_env:
                time.sleep(item["jitter_sec"])

        if conn is not None:
            live_acc_sent = _count_account_sent_today(conn, item["account_id"], today)
            live_wave_sent = _count_wave_sent_today(conn, today)
            if live_acc_sent >= hard_per_acc_cap or live_wave_sent >= hard_wave_cap:
                result["skipped_cap"] += 1
                continue
            live_stopped, _ = is_lead_globally_stopped(
                conn,
                lead_id=item["lead_id"],
                x_handle=item["x_handle"],
                email=str(item["candidate"].get("email") or ""),
                username=str(item["candidate"].get("username") or ""),
            )
            if live_stopped:
                result["skipped_stopped"] += 1
                continue

        acc_clean = {k: v for k, v in item["account"].items() if not k.startswith("_")}
        now = utc_now()
        try:
            resp = driver(acc_clean, item["candidate"], item["dm_text"])
            delivered = bool(
                isinstance(resp, Mapping)
                and resp.get("ok") is True
                and (resp.get("delivered") is True or bool(str(resp.get("message_id") or "").strip()))
            )
            if not delivered:
                raise XDMDriverError(
                    str(resp.get("error") if isinstance(resp, Mapping) else "Unconfirmed X DM delivery")
                )
            ext_id = str(resp.get("message_id") or "").strip() or None
            result["sent"] += 1
            result["per_account_counts"][item["account_id"]] = (
                result["per_account_counts"].get(item["account_id"], 0) + 1
            )
            if conn is not None:
                _sent_deduped, _disp_id, effective_lead_id = _record_sent_x_dm_dispatch(
                    conn,
                    account_id=item["account_id"],
                    lead_id=item["lead_id"],
                    x_handle=item["x_handle"],
                    dm_text=item["dm_text"],
                    external_id=ext_id,
                    sent_date=today,
                    now=now,
                )
                if effective_lead_id is not None and not _has_lead_event_for_external_id(
                    conn, effective_lead_id, "x_dm_sent", ext_id
                ):
                    record_lead_event(
                        conn,
                        effective_lead_id,
                        "x_dm_sent",
                        f"Отправлен X DM @{item['x_handle']} с аккаунта {item['account_id']}",
                        {
                            "account_id": item["account_id"],
                            "x_handle": item["x_handle"],
                            "external_id": ext_id,
                            "channel": "x_dm",
                            "transport": resp.get("transport") if isinstance(resp, Mapping) else "playwright",
                        },
                        created_at=now,
                        commit=False,
                    )
                conn.commit()
        except XDMSessionExpiredError as exc:
            expired_accounts.add(item["account_id"])
            if item["account_id"] not in result["session_expired_accounts"]:
                result["session_expired_accounts"].append(item["account_id"])
            result["failed"] += 1
            safe_exc = _redact_x_error_text(str(exc), proxy_url=item.get("proxy_url"))
            err_msg = f"@{item['x_handle']} ({item['account_id']}): {safe_exc}"
            result["errors"].append(err_msg)
            if conn is not None:
                safe_lead_id = _verified_existing_lead_id(conn, item["lead_id"])
                conn.execute(
                    """
                    INSERT INTO x_dm_dispatches (
                        account_id, lead_id, x_handle, dm_text, status, error_text, sent_date, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'failed', ?, ?, ?, ?)
                    """,
                    (
                        item["account_id"],
                        safe_lead_id,
                        item["x_handle"],
                        item["dm_text"],
                        f"session_expired: {safe_exc}"[:500],
                        today,
                        now,
                        now,
                    ),
                )
                conn.commit()
        except Exception as exc:
            result["failed"] += 1
            safe_exc = _redact_x_error_text(str(exc), proxy_url=item.get("proxy_url"))
            err_msg = f"@{item['x_handle']} ({item['account_id']}): {safe_exc}"
            result["errors"].append(err_msg)
            if conn is not None:
                safe_lead_id = _verified_existing_lead_id(conn, item["lead_id"])
                conn.execute(
                    """
                    INSERT INTO x_dm_dispatches (
                        account_id, lead_id, x_handle, dm_text, status, error_text, sent_date, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'failed', ?, ?, ?, ?)
                    """,
                    (
                        item["account_id"],
                        safe_lead_id,
                        item["x_handle"],
                        item["dm_text"],
                        safe_exc[:500],
                        today,
                        now,
                        now,
                    ),
                )
                conn.commit()

    result["ok"] = result["failed"] == 0 and len(result["errors"]) == 0
    return result
