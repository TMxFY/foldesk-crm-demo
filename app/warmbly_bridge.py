"""Self-hosted Warmbly cold email bridge & cross-channel Global Reply-Stop.

Sacred invariants:
- Rule 1: Strictly SoftUGC branding (zero legacy brand tokens).
- Rule 5: `enqueue_leads_to_warmbly` defaults to `dry_run=True` preview mode.
- Zero fake sends: live dispatch fails closed when API key/HTTP transport is unavailable.
- Global Reply-Stop: EMAIL_REPLY / EMAIL_BOUNCE / EMAIL_UNSUBSCRIBE immediately halt
  pending/in_progress outreach across Telegram, WhatsApp, X DM, Email, and Trojan queues.
"""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import os
import re
import sqlite3
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

from app.db import clean_tg_username_lookup, sql_norm_tg_username_expr, utc_now
from app.events import ensure_events_table, record_lead_event

DEFAULT_WARMBLY_BASE_URL = "http://127.0.0.1:3090"

_CREATOROS_RE = re.compile(r"\bCreator\s*OS\b|creatoros", re.IGNORECASE)
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

STOP_LEAD_STATUSES = frozenset(
    {
        "replied",
        "call_booked",
        "call_scheduled",
        "won",
        "lost",
        "dnc",
        "unsubscribed",
        "bounced",
        "cancelled",
        "canceled",
        "do_not_contact",
    }
)
STOP_AIRTABLE_STATUSES = frozenset(
    {
        "replied",
        "call booked",
        "call_booked",
        "call scheduled",
        "call_scheduled",
        "signed",
        "won",
        "cancelled",
        "canceled",
        "lost",
        "do not contact",
        "do_not_contact",
        "dnc",
        "unsubscribed",
        "bounced",
    }
)
STOP_EVENT_TYPES = frozenset(
    {"global_reply_stop", "call_booked", "email_unsubscribe", "email_bounce", "dnc"}
)
_DNC_LEAD_STATUSES = STOP_LEAD_STATUSES
_DNC_AIRTABLE_STATUSES = STOP_AIRTABLE_STATUSES
_STOP_EVENT_TYPES = STOP_EVENT_TYPES

_WEBHOOK_EVENT_MAP: dict[str, str] = {
    "email_reply": "EMAIL_REPLY",
    "email.reply": "EMAIL_REPLY",
    "email.replied": "EMAIL_REPLY",
    "reply": "EMAIL_REPLY",
    "replied": "EMAIL_REPLY",
    "email_bounce": "EMAIL_BOUNCE",
    "email.bounce": "EMAIL_BOUNCE",
    "email.bounced": "EMAIL_BOUNCE",
    "bounce": "EMAIL_BOUNCE",
    "bounced": "EMAIL_BOUNCE",
    "hard_bounce": "EMAIL_BOUNCE",
    "email_unsubscribe": "EMAIL_UNSUBSCRIBE",
    "email.unsubscribe": "EMAIL_UNSUBSCRIBE",
    "email.unsubscribed": "EMAIL_UNSUBSCRIBE",
    "unsubscribe": "EMAIL_UNSUBSCRIBE",
    "unsubscribed": "EMAIL_UNSUBSCRIBE",
    "opt_out": "EMAIL_UNSUBSCRIBE",
}


def has_creatoros_brand(text: str | None) -> bool:
    return bool(_CREATOROS_RE.search(str(text or "")))


def _normalize_email(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s.startswith("mailto:"):
        s = s[7:].strip()
    if not s or not _EMAIL_RE.match(s):
        return ""
    return s


def _normalize_x_handle(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.search(r"(?:https?://)?(?:www\.)?(?:x\.com|twitter\.com)/@?([A-Za-z0-9_]{1,15})\b", s, re.I)
    if m:
        return m.group(1).lower()
    clean = s.lstrip("@").strip()
    if re.fullmatch(r"[A-Za-z0-9_]{1,15}", clean):
        return clean.lower()
    return ""


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def ensure_warmbly_tables(conn: sqlite3.Connection) -> None:
    """Create isolated bridge tracking & cross-channel stop tables idempotently."""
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
            source_channel TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_global_stops_lead ON global_channel_stops(lead_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_global_stops_email ON global_channel_stops(lower(email))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_global_stops_x ON global_channel_stops(lower(x_handle))"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS warmbly_dispatches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
            email TEXT NOT NULL,
            subject TEXT,
            body TEXT,
            status TEXT NOT NULL DEFAULT 'enqueued' CHECK (
                status IN ('enqueued', 'replied', 'bounced', 'unsubscribed', 'stopped', 'failed')
            ),
            external_id TEXT,
            error_text TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_warmbly_camp_email ON warmbly_dispatches(campaign_id, lower(email))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_warmbly_lead ON warmbly_dispatches(lead_id)"
    )


def is_lead_globally_stopped(
    conn: sqlite3.Connection | None,
    *,
    lead_id: int | None = None,
    email: str | None = None,
    x_handle: str | None = None,
    username: str | None = None,
    phone: str | None = None,
) -> tuple[bool, str]:
    """Return (stopped, reason) if a lead has a Global Reply-Stop, call_booked, DNC, bounce, or unsubscribe."""
    if conn is None:
        return False, ""

    norm_email = _normalize_email(email)
    norm_x = _normalize_x_handle(x_handle)
    norm_user = clean_tg_username_lookup(username) if username else ""
    norm_phone = str(phone or "").strip()

    if _table_exists(conn, "global_channel_stops"):
        clauses: list[str] = []
        params: list[Any] = []
        if lead_id is not None:
            clauses.append("lead_id = ?")
            params.append(int(lead_id))
        if norm_email:
            clauses.append("lower(COALESCE(email, '')) = ?")
            params.append(norm_email)
        if norm_x:
            clauses.append("lower(COALESCE(x_handle, '')) = ?")
            params.append(norm_x)
        if norm_user:
            clauses.append("lower(COALESCE(username, '')) = ?")
            params.append(norm_user)
        if norm_phone:
            digits = re.sub(r"\D", "", norm_phone)[-15:]
            variants = {norm_phone}
            if len(digits) >= 7:
                variants.update({digits, f"+{digits}"})
            ph_p = ",".join("?" for _ in variants)
            clauses.append(f"(phone IS NOT NULL AND phone IN ({ph_p}))")
            params.extend(sorted(variants))
        if clauses:
            row = conn.execute(
                f"SELECT source_channel, reason FROM global_channel_stops WHERE {' OR '.join(clauses)} ORDER BY id DESC LIMIT 1",
                params,
            ).fetchone()
            if row is not None:
                return True, f"global_stop:{row['source_channel']}:{row['reason']}"

    if lead_id is not None and _table_exists(conn, "lead_events"):
        ph = ",".join("?" for _ in _STOP_EVENT_TYPES)
        ev = conn.execute(
            f"SELECT event_type FROM lead_events WHERE lead_id = ? AND event_type IN ({ph}) ORDER BY id DESC LIMIT 1",
            (int(lead_id), *sorted(_STOP_EVENT_TYPES)),
        ).fetchone()
        if ev is not None:
            return True, f"lead_event:{ev['event_type']}"

    if lead_id is not None and _table_exists(conn, "leads"):
        lrow = conn.execute(
            "SELECT status, airtable_status FROM leads WHERE id = ? LIMIT 1",
            (int(lead_id),),
        ).fetchone()
        if lrow is not None:
            st = str(lrow["status"] or "").strip().lower()
            at = str(lrow["airtable_status"] or "").strip().lower()
            if st in _DNC_LEAD_STATUSES:
                return True, f"lead_status:{st}"
            if at in _DNC_AIRTABLE_STATUSES:
                return True, f"airtable_status:{at}"

    if norm_email and _table_exists(conn, "leads"):
        lrow = conn.execute(
            "SELECT id, status, airtable_status FROM leads WHERE lower(COALESCE(email, '')) = ? LIMIT 1",
            (norm_email,),
        ).fetchone()
        if lrow is not None:
            st = str(lrow["status"] or "").strip().lower()
            at = str(lrow["airtable_status"] or "").strip().lower()
            if st in _DNC_LEAD_STATUSES:
                return True, f"lead_status:{st}"
            if at in _DNC_AIRTABLE_STATUSES:
                return True, f"airtable_status:{at}"
            if _table_exists(conn, "lead_events"):
                ph = ",".join("?" for _ in _STOP_EVENT_TYPES)
                ev = conn.execute(
                    f"SELECT event_type FROM lead_events WHERE lead_id = ? AND event_type IN ({ph}) ORDER BY id DESC LIMIT 1",
                    (int(lrow["id"]), *sorted(_STOP_EVENT_TYPES)),
                ).fetchone()
                if ev is not None:
                    return True, f"lead_event:{ev['event_type']}"

    if lead_id is None and norm_user and _table_exists(conn, "leads"):
        lrow = conn.execute(
            f"SELECT id, status, airtable_status FROM leads WHERE {sql_norm_tg_username_expr('username')} = ? LIMIT 1",
            (norm_user,),
        ).fetchone()
        if lrow is not None:
            st = str(lrow["status"] or "").strip().lower()
            at = str(lrow["airtable_status"] or "").strip().lower()
            if st in _DNC_LEAD_STATUSES:
                return True, f"lead_status:{st}"
            if at in _DNC_AIRTABLE_STATUSES:
                return True, f"airtable_status:{at}"
            if _table_exists(conn, "lead_events"):
                ph = ",".join("?" for _ in _STOP_EVENT_TYPES)
                ev = conn.execute(
                    f"SELECT event_type FROM lead_events WHERE lead_id = ? AND event_type IN ({ph}) ORDER BY id DESC LIMIT 1",
                    (int(lrow["id"]), *sorted(_STOP_EVENT_TYPES)),
                ).fetchone()
                if ev is not None:
                    return True, f"lead_event:{ev['event_type']}"

    return False, ""


def _build_default_email_copy(lead: Mapping[str, Any]) -> tuple[str, str]:
    brand = str(lead.get("company") or lead.get("brand") or "your team").strip() or "your team"
    raw_name = str(lead.get("first_name") or lead.get("name") or "").strip()
    first_name = raw_name.split()[0] if raw_name else ""
    if first_name.lower() in {"", "contact", "info", "support", "team", "admin", "sales"}:
        greeting = "Hi,"
    else:
        greeting = f"Hi {first_name},"

    subject = str(lead.get("subject") or "").strip() or f"Quick question on {brand}'s short-form reels"
    body = str(lead.get("body") or lead.get("step1_text") or "").strip()
    if not body:
        body = (
            f"{greeting}\n\n"
            f"We run SoftUGC — AI short-form video production on an owned account network "
            f"(183.5M organic views in 90 days, zero shoots, 13-40x cheaper than clippers).\n\n"
            f"Is scaling short-form distribution for {brand} on your radar this quarter? "
            f"Happy to send 3 quick demo reels if helpful."
        )
    return subject, body


def _collect_copy_strings(lead: Mapping[str, Any], subject: str, body: str) -> list[str]:
    texts = [subject, body]
    for key in (
        "step1_text",
        "step2_text",
        "step3_text",
        "hook",
        "note",
        "company",
        "their_angle",
        "our_angle",
    ):
        val = lead.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    custom_vars = lead.get("variables") or lead.get("custom_variables")
    if isinstance(custom_vars, Mapping):
        for v in custom_vars.values():
            if isinstance(v, str) and v.strip():
                texts.append(v)
    return texts


def _validate_http_url(url: str) -> str:
    """Strictly require http:// or https:// with a non-empty network host (blocks file://, ftp://, etc.)."""
    clean = str(url or "").strip()
    parsed = urllib.parse.urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Unsupported Warmbly URL scheme or missing host: {scheme or '<empty>'}"
        )
    return clean


def _default_http_post(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    safe_url = _validate_http_url(url)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(safe_url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status_code = int(getattr(resp, "status", 200) or 200)
            parsed: Any = {}
            if raw.strip():
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = {"raw": raw}
            return {
                "status_code": status_code,
                "ok": 200 <= status_code < 300,
                "data": parsed,
            }
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", "replace") if hasattr(exc, "read") else str(exc)
        return {
            "status_code": int(getattr(exc, "code", 500) or 500),
            "ok": False,
            "error": err_body or str(exc),
        }
    except Exception as exc:
        return {"status_code": 0, "ok": False, "error": str(exc)}


def _call_http_post_fn(
    http_post_fn: Callable[..., Any],
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> dict[str, Any]:
    sig = inspect.signature(http_post_fn)
    params = list(sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    kw_names = {p.name for p in params}
    if "headers" in kw_names or has_var_kw:
        if "json" in kw_names and "payload" not in kw_names:
            raw = http_post_fn(url, json=payload, headers=headers)
        else:
            raw = http_post_fn(url, payload, headers=headers)
    elif len(params) >= 3:
        raw = http_post_fn(url, payload, headers)
    else:
        raw = http_post_fn(url, payload)

    if isinstance(raw, Mapping):
        out = dict(raw)
        if "ok" not in out:
            sc = int(out.get("status_code") or out.get("status") or 200)
            out["ok"] = 200 <= sc < 300
        return out
    sc = getattr(raw, "status_code", None)
    if sc is not None:
        return {"status_code": int(sc), "ok": 200 <= int(sc) < 300, "data": raw}
    return {"status_code": 200 if raw else 500, "ok": bool(raw), "data": raw}


def enqueue_leads_to_warmbly(
    conn: sqlite3.Connection | None,
    leads: list[dict[str, Any]],
    *,
    campaign_id: str,
    dry_run: bool = True,
    http_post_fn: Callable[..., Any] | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    preview_limit: int = 5,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Push eligible email leads into self-hosted Warmbly with Rule 5 dry-run by default.

    Validations enforced before preview or live dispatch:
    1. Valid non-empty email required.
    2. Lead must NOT be DNC, unsubscribed, bounced, already replied, or globally stopped.
    3. Strictly zero legacy brand tokens across subject, body, and custom variables.
    4. Live dispatch (`dry_run=False`) fails closed if no transport/API key or HTTP error.
    """
    clean_campaign_id = str(campaign_id or "").strip()
    if not clean_campaign_id:
        raise ValueError("campaign_id is required for Warmbly enqueue")

    if conn is not None and not dry_run:
        ensure_warmbly_tables(conn)

    eligible: list[dict[str, Any]] = []
    seen_emails: set[str] = set()
    skipped_no_email = 0
    skipped_dnc = 0
    skipped_replied = 0
    skipped_forbidden_copy = 0
    skipped_duplicate = 0
    violations: list[dict[str, Any]] = []

    for idx, raw_lead in enumerate(leads or ()):
        lead = dict(raw_lead or {})
        email = _normalize_email(lead.get("email") or lead.get("work_email"))
        if not email:
            skipped_no_email += 1
            continue

        if email in seen_emails:
            skipped_duplicate += 1
            continue
        seen_emails.add(email)

        lead_id_val = lead.get("lead_id") if lead.get("lead_id") is not None else lead.get("id")
        try:
            lead_id = int(lead_id_val) if lead_id_val is not None and str(lead_id_val).strip() != "" else None
        except (TypeError, ValueError):
            lead_id = None

        # Resolve lead_id from DB by email if caller omitted it
        if lead_id is None and conn is not None and _table_exists(conn, "leads"):
            lrow = conn.execute(
                "SELECT id FROM leads WHERE lower(COALESCE(email, '')) = ? LIMIT 1",
                (email,),
            ).fetchone()
            if lrow is not None:
                lead_id = int(lrow["id"])

        # DNC / closed / opt-out checks from input dict
        lead_status = str(lead.get("status") or "").strip().lower()
        at_status = str(lead.get("airtable_status") or "").strip().lower()
        if (
            bool(lead.get("dnc"))
            or bool(lead.get("do_not_contact"))
            or bool(lead.get("unsubscribed"))
            or lead_status in _DNC_LEAD_STATUSES
            or at_status in _DNC_AIRTABLE_STATUSES
        ):
            if lead_status == "replied" or at_status == "replied":
                skipped_replied += 1
            else:
                skipped_dnc += 1
            continue

        # Cross-channel DB checks: global stops, DNC status, replied campaign_recipients, dup dispatch
        stopped, stop_reason = is_lead_globally_stopped(
            conn,
            lead_id=lead_id,
            email=email,
            x_handle=lead.get("x_handle") or lead.get("founder_x"),
            username=lead.get("username"),
            phone=lead.get("phone"),
        )
        if stopped:
            if "reply" in stop_reason.lower() or "replied" in stop_reason.lower():
                skipped_replied += 1
            else:
                skipped_dnc += 1
            continue

        if conn is not None and lead_id is not None and _table_exists(conn, "campaign_recipients"):
            rep_row = conn.execute(
                "SELECT 1 FROM campaign_recipients WHERE lead_id = ? AND status = 'replied' LIMIT 1",
                (lead_id,),
            ).fetchone()
            if rep_row is not None:
                skipped_replied += 1
                continue

        if conn is not None and _table_exists(conn, "warmbly_dispatches"):
            dup_row = conn.execute(
                """
                SELECT 1 FROM warmbly_dispatches
                WHERE campaign_id = ? AND lower(email) = ? AND status IN ('enqueued', 'replied', 'stopped', 'unsubscribed', 'bounced')
                LIMIT 1
                """,
                (clean_campaign_id, email),
            ).fetchone()
            if dup_row is not None:
                skipped_duplicate += 1
                continue

        subject, body = _build_default_email_copy(lead)
        copy_blobs = _collect_copy_strings(lead, subject, body)
        if any(has_creatoros_brand(chunk) for chunk in copy_blobs):
            skipped_forbidden_copy += 1
            violations.append(
                {
                    "index": idx,
                    "email": email,
                    "lead_id": lead_id,
                    "reason": "legacy_brand_forbidden_softugc_only",
                }
            )
            continue

        eligible.append(
            {
                "lead_id": lead_id,
                "email": email,
                "name": str(lead.get("name") or "").strip(),
                "company": str(lead.get("company") or lead.get("brand") or "").strip(),
                "website": str(lead.get("website") or lead.get("url") or "").strip(),
                "subject": subject,
                "body": body,
                "variables": {
                    "lead_id": lead_id,
                    "company": str(lead.get("company") or lead.get("brand") or "").strip(),
                    "website": str(lead.get("website") or lead.get("url") or "").strip(),
                    "brand": "SoftUGC",
                },
            }
        )

    cap_preview = max(1, int(preview_limit or 5))
    preview = [
        {
            "lead_id": item["lead_id"],
            "email": item["email"],
            "company": item["company"],
            "subject": item["subject"],
            "body": item["body"],
        }
        for item in eligible[:cap_preview]
    ]

    result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "campaign_id": clean_campaign_id,
        "total_input": len(leads or ()),
        "eligible_count": len(eligible),
        "enqueued": 0,
        "preview_count": len(preview),
        "preview": preview,
        "skipped_no_email": skipped_no_email,
        "skipped_dnc": skipped_dnc,
        "skipped_replied": skipped_replied,
        "skipped_forbidden_copy": skipped_forbidden_copy,
        "skipped_duplicate": skipped_duplicate,
        "violations": violations,
        "errors": [],
    }

    if dry_run or not eligible:
        return result

    resolved_base = (
        str(base_url or os.environ.get("WARMBLY_BASE_URL") or DEFAULT_WARMBLY_BASE_URL)
        .strip()
        .rstrip("/")
    )
    resolved_key = str(
        api_key if api_key is not None else os.environ.get("WARMBLY_API_KEY", "")
    ).strip()

    try:
        resolved_base = _validate_http_url(resolved_base).rstrip("/")
    except ValueError as exc:
        result["ok"] = False
        result["errors"].append(str(exc))
        return result

    if http_post_fn is None and not resolved_key:
        result["ok"] = False
        result["errors"].append("WARMBLY_API_KEY is not configured; refusing unauthenticated live send")
        return result

    quoted_campaign_id = urllib.parse.quote(clean_campaign_id, safe="")
    endpoint = f"{resolved_base}/api/v1/campaigns/{quoted_campaign_id}/leads"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if resolved_key:
        headers["Authorization"] = f"Bearer {resolved_key}"

    payload = {
        "campaign_id": clean_campaign_id,
        "leads": eligible,
    }

    try:
        if http_post_fn is not None:
            resp = _call_http_post_fn(http_post_fn, endpoint, payload, headers)
        else:
            resp = _default_http_post(endpoint, payload, headers, timeout=timeout)
    except Exception as exc:
        result["ok"] = False
        result["errors"].append(f"Warmbly dispatch failed: {exc}")
        return result

    if not resp.get("ok"):
        result["ok"] = False
        result["errors"].append(
            str(resp.get("error") or f"Warmbly returned HTTP {resp.get('status_code')}")
        )
        return result

    now = utc_now()
    ext_batch_id = str(
        (resp.get("data") or {}).get("batch_id")
        if isinstance(resp.get("data"), Mapping)
        else resp.get("batch_id") or ""
    ).strip()

    if conn is not None:
        ensure_warmbly_tables(conn)
        for item in eligible:
            conn.execute(
                """
                INSERT INTO warmbly_dispatches (
                    campaign_id, lead_id, email, subject, body, status, external_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'enqueued', ?, ?, ?)
                """,
                (
                    clean_campaign_id,
                    item["lead_id"],
                    item["email"],
                    item["subject"],
                    item["body"],
                    ext_batch_id or None,
                    now,
                    now,
                ),
            )
            if item["lead_id"] is not None:
                record_lead_event(
                    conn,
                    item["lead_id"],
                    "warmbly_enqueued",
                    f"Добавлен в Cold Email кампанию Warmbly ({clean_campaign_id})",
                    {
                        "campaign_id": clean_campaign_id,
                        "email": item["email"],
                        "subject": item["subject"],
                        "channel": "email",
                    },
                    created_at=now,
                    commit=False,
                )
        conn.commit()

    result["enqueued"] = len(eligible)
    result["response"] = resp
    return result


def global_stop_all_channels_for_lead(
    conn: sqlite3.Connection,
    lead_id: int,
    *,
    reason: str,
    source_channel: str = "email",
    extra_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Stop ALL pending/in_progress outreach across TG/WA/X/Email/Trojan for `lead_id` and log lead_events."""
    lid = int(lead_id)
    clean_reason = str(reason or "global_stop").strip() or "global_stop"
    clean_channel = str(source_channel or "email").strip().lower() or "email"
    now = utc_now()

    ensure_warmbly_tables(conn)

    lead_row = (
        conn.execute(
            "SELECT * FROM leads WHERE id = ? LIMIT 1",
            (lid,),
        ).fetchone()
        if _table_exists(conn, "leads")
        else None
    )

    lead_email = _normalize_email(lead_row["email"]) if lead_row is not None and "email" in lead_row.keys() else ""
    lead_phone = str(lead_row["phone"] or "").strip() if lead_row is not None and "phone" in lead_row.keys() else ""
    lead_user = clean_tg_username_lookup(lead_row["username"]) if lead_row is not None and "username" in lead_row.keys() and lead_row["username"] else ""
    lead_tg_uid = lead_row["telegram_user_id"] if lead_row is not None and "telegram_user_id" in lead_row.keys() else None
    lead_x_handle = ""
    if lead_row is not None:
        for col in ("manual_action_url", "url", "secondary_contact_json"):
            if col in lead_row.keys() and lead_row[col]:
                found_x = _normalize_x_handle(lead_row[col])
                if found_x:
                    lead_x_handle = found_x
                    break

    reason_low = clean_reason.lower()
    is_reply = "reply" in reason_low or "replied" in reason_low
    is_unsub = any(tok in reason_low for tok in ("unsub", "dnc", "opt_out", "opt-out"))
    is_bounce = "bounce" in reason_low

    target_rec_status = "replied" if is_reply else "failed"
    stop_error_text = None if is_reply else f"global_stop:{clean_channel}:{clean_reason}"

    stopped_recipients = 0
    stopped_campaign_ids: set[int] = set()
    stopped_channels: set[str] = set()

    if _table_exists(conn, "campaign_recipients"):
        rec_clauses = ["cr.lead_id = ?"]
        rec_params: list[Any] = [lid]
        if lead_tg_uid is not None:
            rec_clauses.append("cr.telegram_user_id = ?")
            rec_params.append(int(lead_tg_uid))
        if lead_user:
            rec_clauses.append(
                f"(cr.username IS NOT NULL AND {sql_norm_tg_username_expr('cr.username')} = ?)"
            )
            rec_params.append(lead_user)
        if lead_phone:
            digits = re.sub(r"\D", "", lead_phone)[-15:]
            variants = {lead_phone}
            if len(digits) >= 7:
                variants.update({digits, f"+{digits}"})
            ph = ",".join("?" for _ in variants)
            rec_clauses.append(f"(cr.phone IS NOT NULL AND cr.phone IN ({ph}))")
            rec_params.extend(sorted(variants))

        rows = conn.execute(
            f"""
            SELECT cr.id, cr.campaign_id, cr.status,
                   COALESCE(a.provider, 'telegram') AS provider
            FROM campaign_recipients cr
            LEFT JOIN accounts a ON a.id = COALESCE(cr.sent_account_id, cr.assigned_account_id)
            WHERE ({' OR '.join(rec_clauses)})
              AND cr.status IN ('pending', 'in_progress')
            """,
            rec_params,
        ).fetchall()

        for rr in rows:
            conn.execute(
                """
                UPDATE campaign_recipients
                SET status = ?,
                    error_text = COALESCE(?, error_text),
                    updated_at = ?
                WHERE id = ?
                """,
                (target_rec_status, stop_error_text, now, int(rr["id"])),
            )
            stopped_recipients += 1
            if rr["campaign_id"] is not None:
                stopped_campaign_ids.add(int(rr["campaign_id"]))
            prov = str(rr["provider"] or "telegram").strip().lower()
            stopped_channels.add(prov)

    # Stop pending warmbly_dispatches
    stopped_email_rows = 0
    if _table_exists(conn, "warmbly_dispatches"):
        warmbly_status = (
            "replied" if is_reply else "unsubscribed" if is_unsub else "bounced" if is_bounce else "stopped"
        )
        w_clauses = ["lead_id = ?"]
        w_params: list[Any] = [lid]
        if lead_email:
            w_clauses.append("lower(email) = ?")
            w_params.append(lead_email)
        cur_w = conn.execute(
            f"""
            UPDATE warmbly_dispatches
            SET status = ?, error_text = ?, updated_at = ?
            WHERE ({' OR '.join(w_clauses)})
              AND status = 'enqueued'
            """,
            (warmbly_status, f"{clean_channel}:{clean_reason}", now, *w_params),
        )
        stopped_email_rows = int(cur_w.rowcount or 0)
        if stopped_email_rows > 0:
            stopped_channels.add("email")

    # Stop pending X DM queue entries if present
    stopped_x_rows = 0
    if _table_exists(conn, "x_dm_dispatches"):
        x_clauses = ["lead_id = ?"]
        x_params: list[Any] = [lid]
        if lead_x_handle:
            x_clauses.append("lower(x_handle) = ?")
            x_params.append(lead_x_handle)
        cur_x = conn.execute(
            f"""
            UPDATE x_dm_dispatches
            SET status = 'stopped', error_text = ?, updated_at = ?
            WHERE ({' OR '.join(x_clauses)})
              AND status IN ('pending', 'queued')
            """,
            (f"global_stop:{clean_channel}:{clean_reason}", now, *x_params),
        )
        stopped_x_rows = int(cur_x.rowcount or 0)
        if stopped_x_rows > 0:
            stopped_channels.add("x_dm")

    # Stop pending Trojan demo queue items if present
    stopped_trojan_rows = 0
    if _table_exists(conn, "trojan_demo_queue"):
        cur_t = conn.execute(
            """
            UPDATE trojan_demo_queue
            SET status = 'stopped',
                decision_note = ?,
                decided_at = ?,
                updated_at = ?
            WHERE lead_id = ?
              AND status = 'pending'
            """,
            (f"global_stop:{clean_channel}:{clean_reason}", now, now, lid),
        )
        stopped_trojan_rows = int(cur_t.rowcount or 0)
        if stopped_trojan_rows > 0:
            stopped_channels.add("trojan_demo")

    # Persist cross-channel stop record
    conn.execute(
        """
        INSERT INTO global_channel_stops (
            lead_id, email, username, phone, x_handle, source_channel, reason, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            lid if lead_row is not None else None,
            lead_email or None,
            lead_user or None,
            lead_phone or None,
            lead_x_handle or None,
            clean_channel,
            clean_reason,
            now,
        ),
    )

    # Update lead status cleanly without clobbering won deals
    if lead_row is not None:
        prev_status = str(lead_row["status"] or "").strip().lower()
        if is_reply and prev_status not in ("won", "lost"):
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
        elif is_unsub and prev_status != "won":
            conn.execute(
                """
                UPDATE leads
                SET status = 'lost',
                    airtable_status = 'Cancelled',
                    next_step = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (f"DNC ({clean_channel}: {clean_reason})", now, lid),
            )

    event_meta: dict[str, Any] = {
        "source_channel": clean_channel,
        "reason": clean_reason,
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
        "stopped_recipients": stopped_recipients,
        "stopped_campaign_ids": sorted(stopped_campaign_ids),
        "stopped_email_rows": stopped_email_rows,
        "stopped_x_rows": stopped_x_rows,
        "stopped_trojan_rows": stopped_trojan_rows,
        "stopped_channels": sorted(stopped_channels),
        "event_id": int(event_row["id"]) if event_row and event_row.get("id") is not None else None,
    }


def verify_warmbly_webhook_signature(
    raw_body: bytes,
    signature: str | None,
    secret: str | None,
) -> bool:
    """Strictly verify HMAC-SHA256 webhook signature from Warmbly (fail-closed, no raw secret fallback)."""
    clean_secret = str(secret or "").strip()
    if not clean_secret:
        return False
    if not isinstance(raw_body, (bytes, bytearray)):
        return False
    clean_sig = str(signature or "").strip()
    if clean_sig.lower().startswith("sha256="):
        clean_sig = clean_sig[7:].strip()
    if not clean_sig or not re.fullmatch(r"[0-9a-fA-F]{64}", clean_sig):
        return False
    expected = hmac.new(
        clean_secret.encode("utf-8"), bytes(raw_body), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected.lower(), clean_sig.lower())


def _extract_webhook_lead_id_and_email(
    conn: sqlite3.Connection,
    payload: Mapping[str, Any],
) -> tuple[int | None, str]:
    nested_data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    nested_lead = payload.get("lead") if isinstance(payload.get("lead"), Mapping) else {}
    nested_vars = (
        payload.get("variables")
        if isinstance(payload.get("variables"), Mapping)
        else payload.get("custom_variables")
        if isinstance(payload.get("custom_variables"), Mapping)
        else nested_data.get("variables")
        if isinstance(nested_data.get("variables"), Mapping)
        else {}
    )

    lead_id: int | None = None
    for container in (payload, nested_data, nested_lead, nested_vars):
        raw_lid = container.get("lead_id")
        if raw_lid is not None and str(raw_lid).strip() != "":
            try:
                lead_id = int(raw_lid)
                break
            except (TypeError, ValueError):
                continue

    email = ""
    for container in (payload, nested_data, nested_lead, nested_vars):
        for key in ("email", "lead_email", "to_email", "recipient_email", "from_email"):
            cand = _normalize_email(container.get(key))
            if cand:
                email = cand
                break
        if email:
            break

    if lead_id is None and email:
        if _table_exists(conn, "leads"):
            row = conn.execute(
                "SELECT id FROM leads WHERE lower(COALESCE(email, '')) = ? ORDER BY id DESC LIMIT 1",
                (email,),
            ).fetchone()
            if row is not None:
                lead_id = int(row["id"])
        if lead_id is None and _table_exists(conn, "warmbly_dispatches"):
            row = conn.execute(
                "SELECT lead_id FROM warmbly_dispatches WHERE lower(email) = ? AND lead_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                (email,),
            ).fetchone()
            if row is not None:
                lead_id = int(row["lead_id"])

    return lead_id, email


def handle_warmbly_webhook(
    conn: sqlite3.Connection,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Process Warmbly webhook events (`EMAIL_REPLY`, `EMAIL_BOUNCE`, `EMAIL_UNSUBSCRIBE`).

    Immediately triggers `global_stop_all_channels_for_lead` for all three stop events.
    """
    raw_event = str(
        payload.get("event")
        or payload.get("event_type")
        or payload.get("type")
        or ""
    ).strip()
    canonical = _WEBHOOK_EVENT_MAP.get(raw_event.lower(), raw_event.upper())

    if canonical not in ("EMAIL_REPLY", "EMAIL_BOUNCE", "EMAIL_UNSUBSCRIBE"):
        return {
            "ok": True,
            "handled": False,
            "ignored": True,
            "event_type": canonical or "UNKNOWN",
            "global_stop_triggered": False,
            "stopped_recipients": 0,
        }

    ensure_warmbly_tables(conn)
    lead_id, email = _extract_webhook_lead_id_and_email(conn, payload)

    reason_map = {
        "EMAIL_REPLY": "email_reply",
        "EMAIL_BOUNCE": "email_bounce",
        "EMAIL_UNSUBSCRIBE": "email_unsubscribe",
    }
    reason = reason_map[canonical]
    nested_data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    extra_meta = {
        "webhook_event": canonical,
        "email": email or None,
        "campaign_id": payload.get("campaign_id") or nested_data.get("campaign_id"),
        "message_id": payload.get("message_id") or nested_data.get("message_id"),
        "subject": payload.get("subject") or nested_data.get("subject"),
        "reply_snippet": str(
            payload.get("reply_text")
            or payload.get("text")
            or nested_data.get("reply_text")
            or nested_data.get("text")
            or ""
        )[:300]
        or None,
    }

    if lead_id is not None:
        stop_result = global_stop_all_channels_for_lead(
            conn,
            lead_id,
            reason=reason,
            source_channel="email",
            extra_meta=extra_meta,
        )
        return {
            "ok": True,
            "handled": True,
            "event_type": canonical,
            "lead_id": lead_id,
            "email": email or None,
            "global_stop_triggered": True,
            "stopped_recipients": int(stop_result.get("stopped_recipients") or 0),
            "stop_result": stop_result,
        }

    # Lead not yet in `leads` table — still persist email suppression so we never re-email
    now = utc_now()
    if email:
        conn.execute(
            """
            INSERT INTO global_channel_stops (
                lead_id, email, source_channel, reason, created_at
            ) VALUES (NULL, ?, 'email', ?, ?)
            """,
            (email, reason, now),
        )
        conn.execute(
            """
            UPDATE warmbly_dispatches
            SET status = ?, error_text = ?, updated_at = ?
            WHERE lower(email) = ? AND status = 'enqueued'
            """,
            (
                "replied" if canonical == "EMAIL_REPLY" else "bounced" if canonical == "EMAIL_BOUNCE" else "unsubscribed",
                f"email:{reason}",
                now,
                email,
            ),
        )
        conn.commit()

    return {
        "ok": True,
        "handled": True,
        "event_type": canonical,
        "lead_id": None,
        "email": email or None,
        "global_stop_triggered": bool(email),
        "stopped_recipients": 0,
        "stop_result": None,
    }
