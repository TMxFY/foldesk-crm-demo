from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Callable


def _default_urlopen(req: urllib.request.Request | str, timeout: float = 30) -> Any:
    cafile: str | None = None
    try:
        import certifi
        cafile = certifi.where()
    except Exception:
        if os.path.exists("/etc/ssl/cert.pem"):
            cafile = "/etc/ssl/cert.pem"
    ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    return urllib.request.urlopen(req, timeout=timeout, context=ctx)

from app.db import (
    AIRTABLE_PIPELINE_STAGES,
    KEY_TO_AIRTABLE_STATUS,
    ROOT,
    as_dict,
    clean_tg_username_lookup,
    ensure_airtable_pipeline_stages,
    list_pipeline_stages,
    normalize_status,
    sql_norm_tg_username_expr,
    status_to_airtable,
    utc_now,
)
from app.events import record_lead_event
from app.notes import compose_lead_notes_text
from app.leads import (
    _clean_amount,
    _clean_username,
    _parse_offer_type,
    _serialize_offer_type,
    create_lead,
    update_lead,
)

AIRTABLE_API_BASE = "https://api.airtable.com/v0"
DEFAULT_TABLE_NAME = "Leads"
TASKS_TABLE_NAME = "Tasks"
PROJECTS_TABLE_NAME = "Projects"
DEFAULT_REQUESTS_PER_SECOND = 5.0
DEFAULT_MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 0.5
BACKOFF_FACTOR = 2.0

ALLOWED_LEAD_SOURCES = (
    "Website",
    "Referral",
    "Event",
    "Social Media",
    "Email Campaign",
    "Other",
    "Cold outreach",
)
_LEAD_SOURCE_BY_LOWER = {s.lower(): s for s in ALLOWED_LEAD_SOURCES}

COMPUTED_READONLY_FIELDS = frozenset(
    {
        "Days Since Last Contacted",
        "Lead Summary (AI)",
        "Lead Qualification Score (AI)",
        "Number of Associated Tasks",
        "Number of Associated Projects",
        "Created Date",
        "Total Revenue",
        "Total Expenses",
        "Net Profit",
        "Margin",
    }
)

_EXCLUDED_SEGMENTS = frozenset({"ru_expert"})


def _coerce_row_mapping(row: Any) -> dict[str, Any]:
    """Convert sqlite3.Row, Mapping, or row-like objects safely into a plain dict."""
    if row is None:
        return {}
    if isinstance(row, sqlite3.Row):
        return {key: row[key] for key in row.keys()}
    if isinstance(row, Mapping):
        return dict(row)
    keys_fn = getattr(row, "keys", None)
    if callable(keys_fn):
        return {key: row[key] for key in keys_fn()}
    return {}


def _is_truthy_flag(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, (int, float)):
        return int(value) != 0
    s = str(value).strip().lower()
    if s in ("", "0", "false", "no", "off", "null", "none"):
        return False
    if s in ("1", "true", "yes", "on"):
        return True
    try:
        return int(float(s)) != 0
    except ValueError:
        return False


def is_lead_airtable_excluded(
    lead_row: Mapping[str, Any] | sqlite3.Row | None,
    campaign_row: Mapping[str, Any] | sqlite3.Row | None = None,
) -> bool:
    """Return True when a lead or its linked campaign must be isolated from Airtable."""
    lead = _coerce_row_mapping(lead_row)
    if _is_truthy_flag(lead.get("exclude_from_airtable")):
        return True
    if str(lead.get("segment") or "").strip().lower() in _EXCLUDED_SEGMENTS:
        return True

    if campaign_row is not None:
        campaign = _coerce_row_mapping(campaign_row)
        if _is_truthy_flag(campaign.get("exclude_from_airtable")):
            return True
        if str(campaign.get("segment") or "").strip().lower() in _EXCLUDED_SEGMENTS:
            return True

    return False


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[1]) for row in rows if len(row) > 1}


def _sql_lead_not_excluded_clause(
    conn: sqlite3.Connection,
    *,
    alias: str = "leads",
) -> str:
    """Build a schema-safe SQL predicate excluding isolated leads and campaign members."""
    lead_cols = _table_columns(conn, "leads")
    camp_cols = _table_columns(conn, "campaigns")
    rec_cols = _table_columns(conn, "campaign_recipients")

    clauses: list[str] = []
    if "exclude_from_airtable" in lead_cols:
        clauses.append(f"COALESCE({alias}.exclude_from_airtable, 0) = 0")
    if "segment" in lead_cols:
        clauses.append(f"lower(trim(COALESCE({alias}.segment, ''))) != 'ru_expert'")

    camp_excl_parts: list[str] = []
    if "exclude_from_airtable" in camp_cols:
        camp_excl_parts.append("COALESCE(c.exclude_from_airtable, 0) = 1")
    if "segment" in camp_cols:
        camp_excl_parts.append("lower(trim(COALESCE(c.segment, ''))) = 'ru_expert'")

    if camp_excl_parts and "campaign_id" in rec_cols and "id" in camp_cols:
        link_parts: list[str] = []
        if "lead_id" in rec_cols and "id" in lead_cols:
            link_parts.append(f"cr.lead_id = {alias}.id")

        unlinked_parts: list[str] = []
        if "telegram_user_id" in rec_cols and "telegram_user_id" in lead_cols:
            unlinked_parts.append(
                f"({alias}.telegram_user_id IS NOT NULL AND cr.telegram_user_id = {alias}.telegram_user_id)"
            )
        if "username" in rec_cols and "username" in lead_cols:
            norm_cr = sql_norm_tg_username_expr("cr.username")
            norm_lead = sql_norm_tg_username_expr(f"{alias}.username")
            unlinked_parts.append(
                f"({alias}.username IS NOT NULL AND trim({alias}.username) != '' "
                f"AND cr.username IS NOT NULL AND trim(cr.username) != '' "
                f"AND {norm_cr} = {norm_lead})"
            )
        if "phone" in rec_cols and "phone" in lead_cols:
            unlinked_parts.append(
                f"({alias}.phone IS NOT NULL AND trim({alias}.phone) != '' "
                f"AND cr.phone IS NOT NULL AND trim(cr.phone) != '' "
                f"AND cr.phone = {alias}.phone)"
            )

        if unlinked_parts:
            unlinked_sql = " OR ".join(unlinked_parts)
            if "lead_id" in rec_cols:
                link_parts.append(f"(cr.lead_id IS NULL AND ({unlinked_sql}))")
            else:
                link_parts.append(f"({unlinked_sql})")

        if link_parts:
            camp_excl_sql = " OR ".join(camp_excl_parts)
            link_sql = " OR ".join(link_parts)
            clauses.append(
                "NOT EXISTS ("
                "SELECT 1 FROM campaign_recipients cr "
                "JOIN campaigns c ON c.id = cr.campaign_id "
                f"WHERE ({camp_excl_sql}) AND ({link_sql})"
                ")"
            )

    return " AND ".join(clauses) if clauses else "1=1"


def _get_linked_campaigns_for_lead(
    conn: sqlite3.Connection,
    lead: Mapping[str, Any],
) -> list[dict[str, Any]]:
    camp_cols = _table_columns(conn, "campaigns")
    rec_cols = _table_columns(conn, "campaign_recipients")
    if not camp_cols or not rec_cols or "campaign_id" not in rec_cols or "id" not in camp_cols:
        return []

    clauses: list[str] = []
    params: list[Any] = []
    lead_id = lead.get("id")
    has_lead_id_col = "lead_id" in rec_cols

    if lead_id is not None and has_lead_id_col:
        clauses.append("cr.lead_id = ?")
        params.append(int(lead_id))

    unlinked_prefix = "cr.lead_id IS NULL AND " if has_lead_id_col else ""
    tg_uid = lead.get("telegram_user_id")
    if tg_uid is not None and "telegram_user_id" in rec_cols:
        clauses.append(f"({unlinked_prefix}cr.telegram_user_id = ?)")
        params.append(int(tg_uid))

    norm_uname = clean_tg_username_lookup(lead.get("username"))
    if norm_uname and "username" in rec_cols:
        norm_expr = sql_norm_tg_username_expr("cr.username")
        clauses.append(f"({unlinked_prefix}cr.username IS NOT NULL AND {norm_expr} = ?)")
        params.append(norm_uname)

    raw_phone = str(lead.get("phone") or "").strip()
    if raw_phone and "phone" in rec_cols:
        clauses.append(f"({unlinked_prefix}cr.phone = ?)")
        params.append(raw_phone)

    campaigns: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    if clauses:
        sql = (
            "SELECT DISTINCT c.* "
            "FROM campaign_recipients cr "
            "JOIN campaigns c ON c.id = cr.campaign_id "
            f"WHERE {' OR '.join(clauses)} "
            "ORDER BY c.id ASC"
        )
        for row in conn.execute(sql, params).fetchall():
            camp = _coerce_row_mapping(row)
            cid = int(camp["id"])
            if cid not in seen_ids:
                seen_ids.add(cid)
                campaigns.append(camp)

    phone_digits = re.sub(r"\D", "", raw_phone)[-15:] if raw_phone else ""
    if len(phone_digits) >= 7 and "phone" in rec_cols:
        unlinked_cond = "cr.lead_id IS NULL AND " if has_lead_id_col else ""
        phone_rows = conn.execute(
            f"SELECT cr.phone AS cr_phone, c.* "
            f"FROM campaign_recipients cr "
            f"JOIN campaigns c ON c.id = cr.campaign_id "
            f"WHERE {unlinked_cond}cr.phone IS NOT NULL AND trim(cr.phone) != ''"
        ).fetchall()
        for row in phone_rows:
            rd = _coerce_row_mapping(row)
            cr_digits = re.sub(r"\D", "", str(rd.pop("cr_phone", "") or ""))[-15:]
            if cr_digits == phone_digits:
                cid = int(rd["id"])
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    campaigns.append(rd)

    return campaigns


def _is_db_lead_airtable_excluded(
    conn: sqlite3.Connection,
    lead: Mapping[str, Any] | sqlite3.Row | None,
) -> bool:
    lead_dict = _coerce_row_mapping(lead)
    if is_lead_airtable_excluded(lead_dict):
        return True
    for camp in _get_linked_campaigns_for_lead(conn, lead_dict):
        if is_lead_airtable_excluded(lead_dict, camp):
            return True
    return False


def _select_airtable_push_candidates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    lead_cols = _table_columns(conn, "leads")
    excl_sql = _sql_lead_not_excluded_clause(conn, alias="l")
    folder_guard = "AND l.folder_id IS NULL" if "folder_id" in lead_cols else ""
    rows = conn.execute(
        f"""
        SELECT l.* FROM leads l
        WHERE (
            (
                (l.airtable_record_id IS NULL OR trim(l.airtable_record_id) = '')
                {folder_guard}
            )
            OR (
                l.airtable_record_id IS NOT NULL
                AND trim(l.airtable_record_id) != ''
                AND l.updated_at > COALESCE(l.airtable_synced_at, '')
            )
        )
          AND ({excl_sql})
        ORDER BY l.id ASC
        """
    ).fetchall()
    return [
        lead
        for r in rows
        for lead in (_coerce_row_mapping(r),)
        if not _is_db_lead_airtable_excluded(conn, lead)
    ]


def _read_dotenv_values() -> dict[str, str]:
    from app.runtime_config import should_skip_dotenv

    if should_skip_dotenv():
        return {}
    env_path = ROOT / ".env"
    if not env_path.exists():
        return {}
    out: dict[str, str] = {}
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            k = key.strip()
            v = val.strip().strip('"').strip("'")
            if k:
                out[k] = v
    except Exception:
        return {}
    return out


def _resolve_credentials(
    api_key: str | None = None,
    base_id: str | None = None,
    table_name: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[str | None, str | None, str]:
    from app.runtime_config import is_ephemeral_runtime

    dotenv_vals = _read_dotenv_values()
    kv_vals: dict[str, str] = {}
    try:
        if conn is not None:
            rows = conn.execute(
                "SELECT key, value FROM kv_settings WHERE key IN ('airtable_api_key', 'airtable_base_id', 'airtable_table_name')"
            ).fetchall()
            kv_vals = {str(r[0]): str(r[1] or "") for r in rows}
        elif (
            not is_ephemeral_runtime()
            and (ROOT / "data" / "crm.db").exists()
        ):
            with contextlib.closing(sqlite3.connect(ROOT / "data" / "crm.db", timeout=15.0)) as c:
                rows = c.execute(
                    "SELECT key, value FROM kv_settings WHERE key IN ('airtable_api_key', 'airtable_base_id', 'airtable_table_name')"
                ).fetchall()
                kv_vals = {str(r[0]): str(r[1] or "") for r in rows}
    except Exception:
        pass
    resolved_key = (
        api_key
        or os.environ.get("AIRTABLE_API_KEY")
        or os.environ.get("AIRTABLE_TOKEN")
        or dotenv_vals.get("AIRTABLE_API_KEY")
        or dotenv_vals.get("AIRTABLE_TOKEN")
        or kv_vals.get("airtable_api_key")
        or ""
    ).strip() or None
    resolved_base = (
        base_id
        or os.environ.get("AIRTABLE_BASE_ID")
        or dotenv_vals.get("AIRTABLE_BASE_ID")
        or kv_vals.get("airtable_base_id")
        or ""
    ).strip() or None
    resolved_table = (
        table_name
        or os.environ.get("AIRTABLE_TABLE_NAME")
        or dotenv_vals.get("AIRTABLE_TABLE_NAME")
        or kv_vals.get("airtable_table_name")
        or DEFAULT_TABLE_NAME
    ).strip() or DEFAULT_TABLE_NAME
    return resolved_key, resolved_base, resolved_table


def get_airtable_config(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    api_key, base_id, table_name = _resolve_credentials(conn=conn)
    last_sync_at: str | None = None
    last_sync_summary: dict[str, Any] | None = None
    stages: list[dict[str, Any]] = [
        {"key": k, "label": lbl, "position": pos, "color": col}
        for k, lbl, pos, col in AIRTABLE_PIPELINE_STAGES
    ]

    if conn is not None:
        try:
            row = conn.execute(
                "SELECT value, updated_at FROM kv_settings WHERE key = 'airtable_last_sync'"
            ).fetchone()
            if row is not None:
                last_sync_at = row["updated_at"]
                raw_val = row["value"]
                if raw_val:
                    parsed = json.loads(raw_val)
                    if isinstance(parsed, dict):
                        last_sync_summary = parsed
                        if parsed.get("synced_at"):
                            last_sync_at = str(parsed["synced_at"])
        except Exception:
            pass
        try:
            db_stages = list_pipeline_stages(conn)
            if db_stages:
                stages = db_stages
        except Exception:
            pass

    if not base_id and last_sync_summary and last_sync_summary.get("base_id"):
        base_id = str(last_sync_summary["base_id"])

    return {
        "configured": bool((api_key and base_id) or (last_sync_summary and base_id)),
        "base_id": base_id,
        "table_name": table_name,
        "last_sync_at": last_sync_at,
        "last_sync_summary": last_sync_summary,
        "stages": stages,
    }


class _SyncTokenBucket:
    def __init__(
        self,
        rate: float = DEFAULT_REQUESTS_PER_SECOND,
        capacity: float | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._rate = max(float(rate), 0.1)
        self._capacity = float(capacity) if capacity is not None else self._rate
        self._tokens = self._capacity
        self._clock = clock
        self._sleep = sleep
        self._updated = self._clock()

    def acquire(self) -> None:
        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._updated = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return
        wait_seconds = (1.0 - self._tokens) / self._rate
        self._sleep(wait_seconds)
        self._tokens = 0.0
        self._updated = self._clock()


class AirtableRestClient:
    """Synchronous Airtable REST API v0 client with rate-limiting, retries, and injectable transport."""

    def __init__(
        self,
        api_key: str | None = None,
        base_id: str | None = None,
        table_name: str | None = None,
        *,
        opener: Callable[..., Any] | None = None,
        transport: Callable[..., Any] | None = None,
        requests_per_second: float = DEFAULT_REQUESTS_PER_SECOND,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        resolved_key, resolved_base, resolved_table = _resolve_credentials(
            api_key=api_key, base_id=base_id, table_name=table_name
        )
        if not resolved_key or not resolved_base:
            raise ValueError("Не заданы AIRTABLE_API_KEY и AIRTABLE_BASE_ID в .env")
        self.api_key = resolved_key
        self.base_id = resolved_base
        self.table_name = resolved_table
        self._opener = transport or opener or _default_urlopen
        self._max_attempts = max(1, int(max_attempts))
        self._sleep = sleep
        self._limiter = _SyncTokenBucket(
            requests_per_second, clock=clock, sleep=sleep
        )

    def _table_url(self, table: str, record_id: str | None = None) -> str:
        encoded_table = urllib.parse.quote(str(table), safe="")
        url = f"{AIRTABLE_API_BASE}/{self.base_id}/{encoded_table}"
        if record_id:
            encoded_rec = urllib.parse.quote(str(record_id), safe="")
            url = f"{url}/{encoded_rec}"
        return url

    def _request_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        body_bytes: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        attempt = 0
        while True:
            self._limiter.acquire()
            req = urllib.request.Request(
                url, data=body_bytes, headers=headers, method=method.upper()
            )
            try:
                resp = self._opener(req, timeout=30)
                if hasattr(resp, "__enter__"):
                    with resp as r:
                        raw = r.read()
                else:
                    raw = resp.read()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                attempt += 1
                status = exc.code
                retryable = status == 429 or (status is not None and status >= 500)
                if not retryable or attempt >= self._max_attempts:
                    err_body = ""
                    try:
                        err_body = exc.read().decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"Ошибка Airtable API ({status} {method} {url}): {err_body or exc}"
                    ) from exc
                delay = BACKOFF_BASE_SECONDS * (BACKOFF_FACTOR ** (attempt - 1))
                if status == 429 and exc.headers is not None:
                    retry_after = exc.headers.get("Retry-After")
                    if retry_after is not None:
                        try:
                            delay = max(float(retry_after), 0.0)
                        except ValueError:
                            pass
                self._sleep(delay)

    def list_records(
        self,
        table: str | None = None,
        *,
        filter_formula: str | None = None,
        max_records: int | None = None,
    ) -> list[dict[str, Any]]:
        target_table = table or self.table_name
        base_url = self._table_url(target_table)
        records: list[dict[str, Any]] = []
        offset: str | None = None

        while True:
            params: dict[str, str] = {}
            if offset:
                params["offset"] = offset
            if filter_formula:
                params["filterByFormula"] = filter_formula
            if max_records is not None:
                params["maxRecords"] = str(int(max_records))
            url = f"{base_url}?{urllib.parse.urlencode(params)}" if params else base_url
            data = self._request_json("GET", url)
            batch = data.get("records") or []
            if isinstance(batch, list):
                records.extend(batch)
            offset = data.get("offset")
            if not offset:
                break
        return records

    get_records = list_records

    def get_record(self, table: str, record_id: str) -> dict[str, Any]:
        return self._request_json("GET", self._table_url(table, record_id))

    def create_record(
        self,
        table: str,
        fields: dict[str, Any],
        *,
        typecast: bool = True,
    ) -> dict[str, Any]:
        clean_fields = {
            k: v
            for k, v in fields.items()
            if k not in COMPUTED_READONLY_FIELDS and v is not None
        }
        payload: dict[str, Any] = {
            "fields": clean_fields,
            "typecast": bool(typecast),
        }
        return self._request_json("POST", self._table_url(table), payload)

    def update_record(
        self,
        table: str,
        record_id: str,
        fields: dict[str, Any],
        *,
        typecast: bool = True,
    ) -> dict[str, Any]:
        clean_fields = {
            k: v
            for k, v in fields.items()
            if k not in COMPUTED_READONLY_FIELDS and v is not None
        }
        payload: dict[str, Any] = {
            "fields": clean_fields,
            "typecast": bool(typecast),
        }
        return self._request_json("PATCH", self._table_url(table, record_id), payload)


AirtableClient = AirtableRestClient


def _ensure_dirty_tracking_trigger(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_leads_bump_updated_at_after_sync
        AFTER UPDATE ON leads
        FOR EACH ROW
        WHEN NEW.airtable_synced_at IS OLD.airtable_synced_at
             AND OLD.airtable_synced_at IS NOT NULL
             AND NEW.updated_at <= OLD.airtable_synced_at
        BEGIN
            UPDATE leads
            SET updated_at = OLD.airtable_synced_at || '.1'
            WHERE id = NEW.id;
        END;
        """
    )


def _as_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        parts = [_as_str(item) for item in val]
        return ", ".join(p for p in parts if p).strip()
    if isinstance(val, dict):
        return str(val.get("value") or val.get("name") or "").strip()
    return str(val or "").strip()


def _clean_date(value: Any) -> str | None:
    if value is None:
        return None
    s = _as_str(value)
    if not s:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    return s[:10] if len(s) >= 10 else s


def parse_airtable_contact(raw_contact: Any) -> tuple[str | None, str | None]:
    """Extract (@username without '@', phone) from Airtable 'Contact' field."""
    if not raw_contact:
        return None, None
    text = _as_str(raw_contact)
    if not text:
        return None, None

    username: str | None = None
    phone: str | None = None

    # 1. Explicit @handle
    m_at = re.search(r"@([A-Za-z0-9_]{3,32})", text)
    if m_at:
        username = m_at.group(1)
    else:
        # 2. t.me/handle or telegram.me/handle
        m_tme = re.search(
            r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,32})",
            text,
            flags=re.IGNORECASE,
        )
        if m_tme:
            username = m_tme.group(1)

    # 3. Phone number
    text_without_handle = re.sub(
        r"(?:https?://)?(?:t\.me|telegram\.me)/[A-Za-z0-9_]+|@[A-Za-z0-9_]+",
        " ",
        text,
    )
    for m_phone in re.finditer(r"\+?\d[\d\s\-\(\)]{5,}\d", text_without_handle):
        candidate = m_phone.group(0).strip()
        digits = re.sub(r"\D", "", candidate)
        if 7 <= len(digits) <= 15:
            phone = candidate
            break

    # 4. Bare single-word handle (e.g. "narekgevorgyan") when no phone and no spaces/@
    if not username and not phone and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", text):
        username = text

    cleaned_u = _clean_username(username)
    if cleaned_u:
        from app.digest import is_bot_or_service_telegram_username

        if is_bot_or_service_telegram_username(cleaned_u):
            cleaned_u = None

    return cleaned_u, phone


def format_airtable_contact(
    username: str | None,
    phone: str | None,
    existing_contact: str | None = None,
) -> str | None:
    if existing_contact and str(existing_contact).strip():
        return str(existing_contact).strip()
    clean_u = _clean_username(username)
    clean_p = (phone or "").strip() or None
    parts: list[str] = []
    if clean_u:
        parts.append(f"@{clean_u}")
    if clean_p:
        parts.append(clean_p)
    return ", ".join(parts) if parts else None


def normalize_lead_source_for_airtable(raw_source: str | None) -> str:
    if not raw_source:
        return "Cold outreach"
    cleaned = str(raw_source).strip()
    if not cleaned:
        return "Cold outreach"
    return _LEAD_SOURCE_BY_LOWER.get(cleaned.lower(), "Cold outreach")


def _should_preserve_local_lead_source(
    existing_source: str | None,
    pulled_source: str | None,
) -> bool:
    """Keep rich non-allowlisted local lead_source when Airtable returns its normalized 'Cold outreach' fallback."""
    existing_clean = str(existing_source or "").strip()
    if not existing_clean or existing_clean.lower() in _LEAD_SOURCE_BY_LOWER:
        return False
    pulled_clean = str(pulled_source or "").strip()
    return not pulled_clean or pulled_clean.lower() == "cold outreach"


def map_airtable_record_to_lead_fields(
    record: dict[str, Any],
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    rec_id = str(record.get("id") or "").strip() or None
    fields = record.get("fields") or {}

    raw_name = _as_str(fields.get("Lead Name")) or None
    company = _as_str(fields.get("Company")) or None
    username, phone = parse_airtable_contact(fields.get("Contact"))

    raw_status = _as_str(fields.get("Status")) or "New"
    norm_status = normalize_status(raw_status, conn)
    airtable_status = KEY_TO_AIRTABLE_STATUS.get(norm_status, raw_status)

    raw_val = fields.get("Value")
    try:
        amount = _clean_amount(
            _as_str(raw_val) if isinstance(raw_val, (list, dict)) else raw_val
        )
    except ValueError:
        amount = 0

    raw_mval = fields.get("Monthly Value")
    try:
        monthly_value = _clean_amount(
            _as_str(raw_mval) if isinstance(raw_mval, (list, dict)) else raw_mval
        )
    except ValueError:
        monthly_value = 0

    url = _as_str(fields.get("Website")) or None
    niche = _as_str(fields.get("Niche")) or None
    offer_type = _parse_offer_type(fields.get("Offer Type"))
    offer_details = _as_str(fields.get("Offer Details")) or None
    next_step = _as_str(fields.get("Next Step")) or None
    next_follow_up = _clean_date(fields.get("Next Follow-up"))
    last_contacted = _clean_date(fields.get("Last Contacted"))
    lead_source = _as_str(fields.get("Lead Source")) or None
    note = _as_str(fields.get("Notes")) or None

    name = raw_name or company or (f"@{username}" if username else None) or phone
    return {
        "airtable_record_id": rec_id,
        "name": name,
        "company": company,
        "status": norm_status,
        "airtable_status": airtable_status,
        "amount": amount,
        "monthly_value": monthly_value,
        "username": username,
        "phone": phone,
        "url": url,
        "niche": niche,
        "offer_type": offer_type,
        "offer_details": offer_details,
        "next_step": next_step,
        "next_follow_up": next_follow_up,
        "last_contacted": last_contacted,
        "lead_source": lead_source,
        "note": note,
    }


def map_lead_to_airtable_fields(lead: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    lead_name = (
        (lead.get("name") or "").strip()
        or (lead.get("company") or "").strip()
        or (f"@{lead['username']}" if lead.get("username") else "")
        or (lead.get("phone") or "").strip()
        or f"Lead #{lead.get('id') or ''}".strip()
    )
    fields["Lead Name"] = lead_name
    fields["Status"] = status_to_airtable(lead.get("status"))
    fields["Lead Source"] = normalize_lead_source_for_airtable(lead.get("lead_source"))

    if lead.get("company"):
        fields["Company"] = str(lead["company"]).strip()

    amt = int(lead.get("amount") or 0)
    if amt > 0:
        fields["Value"] = amt

    monthly = int(lead.get("monthly_value") or 0)
    if monthly > 0:
        fields["Monthly Value"] = monthly

    contact = format_airtable_contact(lead.get("username"), lead.get("phone"))
    if contact:
        fields["Contact"] = contact

    if lead.get("url"):
        fields["Website"] = str(lead["url"]).strip()

    if lead.get("niche"):
        fields["Niche"] = str(lead["niche"]).strip()

    offer_types = _parse_offer_type(lead.get("offer_type"))
    if offer_types:
        fields["Offer Type"] = offer_types

    if lead.get("offer_details"):
        fields["Offer Details"] = str(lead["offer_details"]).strip()

    if lead.get("next_step"):
        fields["Next Step"] = str(lead["next_step"]).strip()

    next_fu = _clean_date(lead.get("next_follow_up"))
    if next_fu:
        fields["Next Follow-up"] = next_fu

    last_ct = _clean_date(lead.get("last_contacted"))
    if last_ct:
        fields["Last Contacted"] = last_ct

    if lead.get("note"):
        fields["Notes"] = str(lead["note"]).strip()

    for ro_field in COMPUTED_READONLY_FIELDS:
        fields.pop(ro_field, None)

    return fields


def _find_matching_crm_lead(
    conn: sqlite3.Connection,
    mapped: dict[str, Any],
) -> dict[str, Any] | None:
    rec_id = str(mapped.get("airtable_record_id") or "").strip()
    if rec_id:
        row = conn.execute(
            "SELECT * FROM leads WHERE airtable_record_id = ? ORDER BY id ASC LIMIT 1",
            (rec_id,),
        ).fetchone()
        if row is not None:
            return as_dict(row)

    tg_uid = mapped.get("telegram_user_id")
    if tg_uid is not None:
        row = conn.execute(
            """
            SELECT * FROM leads
            WHERE telegram_user_id = ?
              AND (airtable_record_id IS NULL OR trim(airtable_record_id) = '' OR airtable_record_id = ?)
            ORDER BY id ASC LIMIT 1
            """,
            (int(tg_uid), rec_id),
        ).fetchone()
        if row is not None:
            return as_dict(row)

    username = mapped.get("username")
    if username:
        row = conn.execute(
            """
            SELECT * FROM leads
            WHERE username IS NOT NULL AND lower(username) = lower(?)
              AND (airtable_record_id IS NULL OR trim(airtable_record_id) = '' OR airtable_record_id = ?)
            ORDER BY id ASC LIMIT 1
            """,
            (username, rec_id),
        ).fetchone()
        if row is not None:
            return as_dict(row)

    phone = mapped.get("phone")
    if phone:
        row = conn.execute(
            """
            SELECT * FROM leads
            WHERE phone IS NOT NULL AND phone = ?
              AND (airtable_record_id IS NULL OR trim(airtable_record_id) = '' OR airtable_record_id = ?)
            ORDER BY id ASC LIMIT 1
            """,
            (phone, rec_id),
        ).fetchone()
        if row is not None:
            return as_dict(row)
        phone_digits = re.sub(r"\D", "", phone)[-15:]
        if len(phone_digits) >= 7:
            for cand in conn.execute(
                """
                SELECT * FROM leads
                WHERE phone IS NOT NULL
                  AND (airtable_record_id IS NULL OR trim(airtable_record_id) = '' OR airtable_record_id = ?)
                ORDER BY id ASC
                """,
                (rec_id,),
            ).fetchall():
                cand_digits = re.sub(r"\D", "", str(cand["phone"] or ""))[-15:]
                if cand_digits and cand_digits == phone_digits:
                    return as_dict(cand)

    return None


def _next_monotonic_sync_ts(
    synced_at: str,
    old_synced: str | None,
    old_updated: str | None,
) -> str:
    cand = str(synced_at or "").strip() or utc_now()
    prev_s = str(old_synced or "").strip()
    prev_u = str(old_updated or "").strip()
    ceiling = max(prev_s, prev_u)
    if not ceiling or cand > ceiling:
        return cand
    base = ceiling[:19] if len(ceiling) >= 19 else cand[:19]
    try:
        dt = datetime.fromisoformat(base.replace(" ", "T"))
        advanced = (dt + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
        if advanced > ceiling:
            return advanced
    except Exception:
        pass
    return f"{ceiling}z"


def _mark_lead_synced(
    conn: sqlite3.Connection,
    lead_id: int,
    *,
    airtable_record_id: str | None,
    airtable_status: str | None,
    synced_at: str,
) -> str:
    row = conn.execute(
        "SELECT updated_at, airtable_synced_at FROM leads WHERE id = ?",
        (int(lead_id),),
    ).fetchone()
    old_updated = row["updated_at"] if row is not None else None
    old_synced = row["airtable_synced_at"] if row is not None else None
    effective_ts = _next_monotonic_sync_ts(synced_at, old_synced, old_updated)
    conn.execute(
        """
        UPDATE leads
        SET airtable_record_id = COALESCE(?, airtable_record_id),
            airtable_status = COALESCE(?, airtable_status),
            updated_at = ?,
            airtable_synced_at = ?
        WHERE id = ?
        """,
        (airtable_record_id, airtable_status, effective_ts, effective_ts, int(lead_id)),
    )
    return effective_ts


def _normalize_lead_compare_value(
    key: str,
    val: Any,
    conn: sqlite3.Connection | None = None,
) -> Any:
    if key in ("amount", "monthly_value"):
        try:
            return int(val or 0)
        except (TypeError, ValueError):
            return 0
    if key == "offer_type":
        return tuple(_parse_offer_type(val))
    if key == "username":
        return (_clean_username(val) or "").casefold()
    if key == "status":
        raw = str(val or "").strip()
        if not raw:
            return "new"
        try:
            return normalize_status(raw, conn).strip().lower()
        except ValueError:
            return raw.lower()
    if key in ("next_follow_up", "last_contacted"):
        return _clean_date(val) or ""
    return str(val or "").strip()


def _is_redundant_company_for_lead(
    name_val: Any,
    company_val: Any,
    url_val: Any = None,
) -> bool:
    comp_raw = str(company_val or "").strip()
    if not comp_raw:
        return False
    try:
        from app.hygiene import clean_crm_lead_names

        _, cleaned_comp = clean_crm_lead_names(
            str(name_val or "").strip(),
            comp_raw,
            str(url_val or "").strip() or None,
        )
        return cleaned_comp is None
    except Exception:
        return comp_raw.casefold() == str(name_val or "").strip().casefold()


def _normalize_airtable_remote_value(
    field_name: str,
    val: Any,
    *,
    lead_name: Any = None,
    lead_url: Any = None,
) -> Any:
    if field_name in ("Value", "Monthly Value"):
        try:
            return int(float(val or 0))
        except (TypeError, ValueError):
            return 0
    if field_name == "Offer Type":
        return tuple(_parse_offer_type(val))
    if field_name in ("Next Follow-up", "Last Contacted"):
        return _clean_date(val) or ""
    if field_name == "Contact":
        u, p = parse_airtable_contact(val)
        return ((u or "").casefold(), re.sub(r"\D", "", p or "")[-15:])
    if field_name == "Company":
        s = _as_str(val).strip()
        if not s:
            return ""
        if lead_name and _is_redundant_company_for_lead(lead_name, s, lead_url):
            return ""
        return s
    if field_name == "Lead Source":
        return normalize_lead_source_for_airtable(val)
    return _as_str(val).strip()


def _airtable_fields_match_remote(
    local_fields: dict[str, Any],
    remote_fields: dict[str, Any],
    *,
    lead: dict[str, Any] | None = None,
) -> bool:
    if not isinstance(remote_fields, dict):
        return False
    lead_name = (lead or {}).get("name") or local_fields.get("Lead Name")
    lead_url = (lead or {}).get("url") or local_fields.get("Website")
    compare_keys = (
        "Lead Name",
        "Status",
        "Lead Source",
        "Company",
        "Value",
        "Monthly Value",
        "Contact",
        "Website",
        "Niche",
        "Offer Type",
        "Offer Details",
        "Next Step",
        "Next Follow-up",
        "Last Contacted",
        "Notes",
    )
    for k in compare_keys:
        loc_norm = _normalize_airtable_remote_value(
            k, local_fields.get(k), lead_name=lead_name, lead_url=lead_url
        )
        rem_norm = _normalize_airtable_remote_value(
            k, remote_fields.get(k), lead_name=lead_name, lead_url=lead_url
        )
        if loc_norm != rem_norm:
            return False
    return True


def _compute_effective_lead_patch(
    existing: dict[str, Any],
    patch: dict[str, Any],
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    diff: dict[str, Any] = {}
    for key, new_val in patch.items():
        old_norm = _normalize_lead_compare_value(key, existing.get(key), conn)
        new_norm = _normalize_lead_compare_value(key, new_val, conn)
        if old_norm != new_norm:
            diff[key] = new_val
    return diff


def prune_redundant_airtable_synced_events(conn: sqlite3.Connection) -> dict[str, int]:
    """Compact bloated lead_events by keeping only the latest airtable_synced event per lead_id.

    Never touches any non-'airtable_synced' event_type.
    """
    before = int(
        conn.execute(
            "SELECT COUNT(*) FROM lead_events WHERE event_type = 'airtable_synced'"
        ).fetchone()[0]
        or 0
    )
    if before == 0:
        return {"deleted": 0, "remaining": 0}
    cur = conn.execute(
        """
        DELETE FROM lead_events
        WHERE event_type = 'airtable_synced'
          AND id NOT IN (
              SELECT MAX(id)
              FROM lead_events
              WHERE event_type = 'airtable_synced'
              GROUP BY lead_id
          )
        """
    )
    deleted = int(cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0)
    conn.commit()
    remaining = int(
        conn.execute(
            "SELECT COUNT(*) FROM lead_events WHERE event_type = 'airtable_synced'"
        ).fetchone()[0]
        or 0
    )
    return {"deleted": deleted, "remaining": remaining}


def _resolve_related_lead_id(
    conn: sqlite3.Connection,
    related_lead_field: Any,
) -> int | None:
    if not related_lead_field:
        return None
    rec_ids: list[str] = []
    if isinstance(related_lead_field, list):
        rec_ids = [str(x).strip() for x in related_lead_field if str(x).strip()]
    elif isinstance(related_lead_field, str):
        rec_ids = [related_lead_field.strip()]
    excl_sql = _sql_lead_not_excluded_clause(conn, alias="l")
    for rec_id in rec_ids:
        row = conn.execute(
            f"SELECT l.* FROM leads l WHERE l.airtable_record_id = ? AND ({excl_sql}) LIMIT 1",
            (rec_id,),
        ).fetchone()
        if row is not None and not _is_db_lead_airtable_excluded(conn, row):
            return int(row["id"])
    return None


def _upsert_calendar_event(
    conn: sqlite3.Connection,
    *,
    source: str,
    external_id: str,
    title: str,
    event_type: str,
    start_at: str,
    lead_id: int | None,
    notes: str | None,
    status: str,
    now: str,
) -> int:
    existing = conn.execute(
        "SELECT id FROM calendar_events WHERE source = ? AND external_id = ? LIMIT 1",
        (source, external_id),
    ).fetchone()
    if existing is not None:
        ev_id = int(existing["id"])
        conn.execute(
            """
            UPDATE calendar_events
            SET title = ?,
                event_type = ?,
                start_at = ?,
                all_day = 1,
                lead_id = COALESCE(?, lead_id),
                notes = COALESCE(?, notes),
                status = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (title, event_type, start_at, lead_id, notes, status, now, ev_id),
        )
        return ev_id

    cur = conn.execute(
        """
        INSERT INTO calendar_events (
            title, event_type, start_at, end_at, all_day,
            lead_id, meet_link, notes, status, source, external_id,
            created_at, updated_at
        ) VALUES (?, ?, ?, NULL, 1, ?, NULL, ?, ?, ?, ?, ?, ?)
        """,
        (title, event_type, start_at, lead_id, notes, status, source, external_id, now, now),
    )
    return int(cur.lastrowid)


def _sync_tasks_and_projects(
    conn: sqlite3.Connection,
    client: Any,
    now: str,
) -> tuple[int, int]:
    synced_tasks = 0
    synced_projects = 0

    # 1. Tasks
    try:
        task_records = client.list_records(TASKS_TABLE_NAME)
    except Exception:
        task_records = []

    for rec in task_records or []:
        rec_id = str(rec.get("id") or "").strip()
        fields = rec.get("fields") or {}
        title = (_as_str(fields.get("Task Name")) or _as_str(fields.get("Name"))).strip()
        due_date = _clean_date(fields.get("Due Date"))
        if not rec_id or not title or not due_date:
            continue
        lead_id = _resolve_related_lead_id(conn, fields.get("Related Lead"))
        notes = (_as_str(fields.get("Description")) or _as_str(fields.get("Notes"))).strip() or None
        raw_status = _as_str(fields.get("Status")).lower()
        status = (
            "completed"
            if raw_status in ("completed", "done", "сделано", "завершено")
            else ("cancelled" if raw_status in ("cancelled", "canceled") else "scheduled")
        )
        _upsert_calendar_event(
            conn,
            source="airtable_task",
            external_id=rec_id,
            title=title,
            event_type="task_deadline",
            start_at=due_date,
            lead_id=lead_id,
            notes=notes,
            status=status,
            now=now,
        )
        synced_tasks += 1

    # 2. Projects
    try:
        project_records = client.list_records(PROJECTS_TABLE_NAME)
    except Exception:
        project_records = []

    for rec in project_records or []:
        rec_id = str(rec.get("id") or "").strip()
        fields = rec.get("fields") or {}
        title = (_as_str(fields.get("Project Name")) or _as_str(fields.get("Name"))).strip()
        end_date = _clean_date(fields.get("End Date"))
        if not rec_id or not title or not end_date:
            continue
        lead_id = _resolve_related_lead_id(conn, fields.get("Related Lead"))
        notes = (
            _as_str(fields.get("Project Description"))
            or _as_str(fields.get("Description"))
            or _as_str(fields.get("Notes"))
        ).strip() or None
        raw_status = _as_str(fields.get("Status")).lower()
        status = (
            "completed"
            if raw_status in ("completed", "done", "сделано", "завершено")
            else ("cancelled" if raw_status in ("cancelled", "canceled") else "scheduled")
        )
        _upsert_calendar_event(
            conn,
            source="airtable_project",
            external_id=rec_id,
            title=title,
            event_type="project_deadline",
            start_at=end_date,
            lead_id=lead_id,
            notes=notes,
            status=status,
            now=now,
        )
        synced_projects += 1

    return synced_tasks, synced_projects


def pull_from_airtable(
    conn: sqlite3.Connection,
    *,
    client: Any = None,
    preserve_dirty: bool = False,
    preloaded_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _ensure_dirty_tracking_trigger(conn)
    stages = ensure_airtable_pipeline_stages(conn)
    if client is None:
        client = AirtableRestClient()

    table_name = getattr(client, "table_name", None) or DEFAULT_TABLE_NAME
    records = preloaded_records if preloaded_records is not None else client.list_records(table_name)
    now = utc_now()

    pulled_leads = 0
    created_in_crm = 0
    updated_in_crm = 0

    for record in records or []:
        if not isinstance(record, dict):
            continue
        mapped = map_airtable_record_to_lead_fields(record, conn)
        if not any(
            (
                mapped.get("name"),
                mapped.get("username"),
                mapped.get("phone"),
                mapped.get("company"),
            )
        ):
            continue

        pulled_leads += 1
        existing = _find_matching_crm_lead(conn, mapped)

        if existing is not None:
            if _is_db_lead_airtable_excluded(conn, existing):
                continue
            lead_id = int(existing["id"])
            is_dirty = bool(
                (
                    existing.get("airtable_record_id")
                    and existing.get("airtable_synced_at")
                    and str(existing.get("updated_at") or "")
                    > str(existing.get("airtable_synced_at") or "")
                )
                or (
                    not existing.get("airtable_record_id")
                    and (
                        (existing.get("status") or "new") != "new"
                        or int(existing.get("amount") or 0) > 0
                        or bool(str(existing.get("note") or "").strip())
                        or bool(str(existing.get("next_step") or "").strip())
                    )
                )
            )
            if preserve_dirty and is_dirty:
                amt_patch: dict[str, Any] = {}
                if int(existing.get("amount") or 0) == 0 and int(mapped.get("amount") or 0) > 0:
                    amt_patch["amount"] = int(mapped["amount"])
                if int(existing.get("monthly_value") or 0) == 0 and int(mapped.get("monthly_value") or 0) > 0:
                    amt_patch["monthly_value"] = int(mapped["monthly_value"])
                if not existing.get("airtable_record_id") and mapped.get("airtable_record_id"):
                    amt_patch["airtable_record_id"] = mapped["airtable_record_id"]
                effective_amt_patch = _compute_effective_lead_patch(existing, amt_patch, conn)
                if effective_amt_patch:
                    update_lead(conn, lead_id, **effective_amt_patch)
                    updated_in_crm += 1
                continue

            raw_fields = record.get("fields") or {}
            patch: dict[str, Any] = {
                "status": mapped["status"],
                "airtable_status": mapped["airtable_status"],
                "airtable_record_id": mapped["airtable_record_id"],
            }
            for key in (
                "name",
                "company",
                "username",
                "phone",
                "url",
                "niche",
                "offer_details",
                "next_step",
                "next_follow_up",
                "last_contacted",
                "lead_source",
                "note",
            ):
                if key == "lead_source" and _should_preserve_local_lead_source(
                    existing.get("lead_source"), mapped.get("lead_source")
                ):
                    continue
                if mapped.get(key) is not None:
                    patch[key] = mapped[key]
            from app.digest import is_bot_or_service_telegram_username

            if mapped.get("username") is None and is_bot_or_service_telegram_username(
                existing.get("username") if isinstance(existing, dict) else None
            ):
                patch["username"] = None
            if mapped.get("offer_type"):
                patch["offer_type"] = mapped["offer_type"]
            raw_val = raw_fields.get("Value")
            if mapped.get("amount") is not None and (
                int(mapped["amount"] or 0) > 0
                or (raw_val is not None and _as_str(raw_val) in ("0", "0.0", "$0"))
                or not int(existing.get("amount") or 0)
            ):
                patch["amount"] = mapped["amount"]
            raw_mval = raw_fields.get("Monthly Value")
            if mapped.get("monthly_value") is not None and (
                int(mapped["monthly_value"] or 0) > 0
                or (raw_mval is not None and _as_str(raw_mval) in ("0", "0.0", "$0"))
                or not int(existing.get("monthly_value") or 0)
            ):
                patch["monthly_value"] = mapped["monthly_value"]

            if (
                patch.get("company")
                and not existing.get("company")
                and _is_redundant_company_for_lead(
                    existing.get("name") or mapped.get("name"),
                    patch.get("company"),
                    existing.get("url") or mapped.get("url"),
                )
            ):
                patch.pop("company", None)

            effective_patch = _compute_effective_lead_patch(existing, patch, conn)
            if not effective_patch:
                if not existing.get("airtable_synced_at"):
                    _mark_lead_synced(
                        conn,
                        lead_id,
                        airtable_record_id=mapped["airtable_record_id"],
                        airtable_status=mapped["airtable_status"],
                        synced_at=now,
                    )
                continue

            update_lead(conn, lead_id, **effective_patch)
            synced_ts = _mark_lead_synced(
                conn,
                lead_id,
                airtable_record_id=mapped["airtable_record_id"],
                airtable_status=mapped["airtable_status"],
                synced_at=now,
            )
            record_lead_event(
                conn,
                lead_id,
                "airtable_synced",
                f"Синхронизирован с Airtable ({mapped['airtable_status']})",
                {
                    "airtable_record_id": mapped["airtable_record_id"],
                    "airtable_status": mapped["airtable_status"],
                    "direction": "pull",
                },
                created_at=synced_ts,
            )
            updated_in_crm += 1
        else:
            created = create_lead(
                conn,
                name=mapped["name"],
                username=mapped["username"],
                phone=mapped["phone"],
                status=mapped["status"],
                note=mapped["note"],
                next_step=mapped["next_step"],
                url=mapped["url"],
                amount=mapped["amount"],
                company=mapped["company"],
                niche=mapped["niche"],
                offer_type=mapped["offer_type"],
                offer_details=mapped["offer_details"],
                monthly_value=mapped["monthly_value"],
                lead_source=mapped["lead_source"],
                next_follow_up=mapped["next_follow_up"],
                last_contacted=mapped["last_contacted"],
                airtable_record_id=mapped["airtable_record_id"],
            )
            lead_id = int(created["id"])
            _mark_lead_synced(
                conn,
                lead_id,
                airtable_record_id=mapped["airtable_record_id"],
                airtable_status=mapped["airtable_status"],
                synced_at=now,
            )
            record_lead_event(
                conn,
                lead_id,
                "airtable_synced",
                f"Импортирован из Airtable ({mapped['airtable_status']})",
                {
                    "airtable_record_id": mapped["airtable_record_id"],
                    "airtable_status": mapped["airtable_status"],
                    "direction": "pull",
                },
                created_at=now,
            )
            created_in_crm += 1

    remote_rec_ids = {
        str(r.get("id") or "").strip()
        for r in (records or [])
        if isinstance(r, dict) and str(r.get("id") or "").strip()
    }
    if isinstance(records, list) and remote_rec_ids:
        excl_sql = _sql_lead_not_excluded_clause(conn, alias="l")
        linked_rows = conn.execute(
            f"""
            SELECT l.*
            FROM leads l
            WHERE l.airtable_record_id IS NOT NULL AND trim(l.airtable_record_id) != ''
              AND ({excl_sql})
            """
        ).fetchall()
        stale_ids = []
        for lrow in linked_rows:
            if _is_db_lead_airtable_excluded(conn, lrow):
                continue
            lid = int(lrow["id"])
            rec_id = str(lrow["airtable_record_id"] or "").strip()
            if not rec_id or rec_id in remote_rec_ids:
                continue
            if (
                preserve_dirty
                and lrow["airtable_synced_at"]
                and str(lrow["updated_at"] or "") > str(lrow["airtable_synced_at"] or "")
            ):
                continue
            stale_ids.append(lid)
        if stale_ids:
            ph = ",".join("?" for _ in stale_ids)
            conn.execute(
                f"UPDATE campaign_recipients SET lead_id = NULL, updated_at = ? WHERE lead_id IN ({ph})",
                [now, *stale_ids],
            )
            conn.execute(
                f"UPDATE dialogs SET lead_id = NULL, updated_at = ? WHERE lead_id IN ({ph})",
                [now, *stale_ids],
            )
            conn.execute(
                f"UPDATE calendar_events SET lead_id = NULL, updated_at = ? WHERE lead_id IN ({ph})",
                [now, *stale_ids],
            )
            conn.execute(
                f"UPDATE bot_seen_updates SET lead_id = NULL WHERE lead_id IN ({ph})",
                stale_ids,
            )
            conn.execute(f"DELETE FROM reminders WHERE lead_id IN ({ph})", stale_ids)
            conn.execute(f"DELETE FROM notes WHERE lead_id IN ({ph})", stale_ids)
            conn.execute(f"DELETE FROM tasks WHERE lead_id IN ({ph})", stale_ids)
            conn.execute(f"DELETE FROM property_values WHERE lead_id IN ({ph})", stale_ids)
            conn.execute(f"DELETE FROM lead_events WHERE lead_id IN ({ph})", stale_ids)
            conn.execute(f"DELETE FROM leads WHERE id IN ({ph})", stale_ids)

    synced_tasks, synced_projects = _sync_tasks_and_projects(conn, client, now)
    conn.commit()

    return {
        "ok": True,
        "pulled_leads": pulled_leads,
        "created_in_crm": created_in_crm,
        "updated_in_crm": updated_in_crm,
        "synced_tasks": synced_tasks,
        "synced_projects": synced_projects,
        "stages": stages,
        "synced_at": now,
    }


def _build_remote_airtable_index(
    conn: sqlite3.Connection,
    records: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    claimed_rec_ids = {
        str(r[0]).strip()
        for r in conn.execute(
            "SELECT airtable_record_id FROM leads WHERE airtable_record_id IS NOT NULL AND trim(airtable_record_id) != ''"
        ).fetchall()
        if r and r[0] and str(r[0]).strip()
    }
    by_username: dict[str, dict[str, Any]] = {}
    by_phone: dict[str, dict[str, Any]] = {}
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        rid = str(rec.get("id") or "").strip()
        if not rid or rid in claimed_rec_ids:
            continue
        fields = rec.get("fields") or {}
        rec_u, rec_p = parse_airtable_contact(fields.get("Contact"))
        if rec_u:
            by_username.setdefault(rec_u.casefold(), rec)
        if rec_p:
            p_digits = re.sub(r"\D", "", rec_p)[-15:]
            if len(p_digits) >= 7:
                by_phone.setdefault(p_digits, rec)
    return {
        "claimed": claimed_rec_ids,
        "by_username": by_username,
        "by_phone": by_phone,
    }


def _find_remote_airtable_record(
    client: Any,
    table_name: str,
    lead: dict[str, Any],
    *,
    conn: sqlite3.Connection | None = None,
    remote_index: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if is_lead_airtable_excluded(lead) or (
        conn is not None and _is_db_lead_airtable_excluded(conn, lead)
    ):
        return None
    target_username = _clean_username(lead.get("username"))
    raw_phone = str(lead.get("phone") or "").strip()
    target_digits = re.sub(r"\D", "", raw_phone)[-15:] if raw_phone else ""
    if not target_username and len(target_digits) < 7:
        return None

    idx = remote_index
    if idx is None:
        try:
            records = client.list_records(table_name)
        except Exception:
            return None
        if conn is not None:
            idx = _build_remote_airtable_index(conn, records)
        else:
            idx = {"claimed": set(), "by_username": {}, "by_phone": {}}
            for rec in records or []:
                rid = str(rec.get("id") or "").strip()
                if not rid:
                    continue
                rec_u, rec_p = parse_airtable_contact((rec.get("fields") or {}).get("Contact"))
                if rec_u:
                    idx["by_username"].setdefault(rec_u.casefold(), rec)
                if rec_p:
                    pd = re.sub(r"\D", "", rec_p)[-15:]
                    if len(pd) >= 7:
                        idx["by_phone"].setdefault(pd, rec)

    claimed: set[str] = idx["claimed"]
    if target_username:
        cand = idx["by_username"].get(target_username.casefold())
        if cand and str(cand.get("id") or "").strip() not in claimed:
            return cand
    if len(target_digits) >= 7:
        cand = idx["by_phone"].get(target_digits)
        if cand and str(cand.get("id") or "").strip() not in claimed:
            return cand
    return None


def push_lead_to_airtable(
    conn: sqlite3.Connection,
    lead_id: int,
    *,
    client: Any = None,
    remote_index: dict[str, Any] | None = None,
    remote_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _ensure_dirty_tracking_trigger(conn)
    row = conn.execute("SELECT * FROM leads WHERE id = ?", (int(lead_id),)).fetchone()
    if row is None:
        raise LookupError("lead")
    lead = as_dict(row)
    if _is_db_lead_airtable_excluded(conn, lead):
        return {
            "ok": True,
            "action": "skipped_excluded",
            "excluded": True,
            "skipped": True,
            "reason": "excluded_from_airtable",
            "lead_id": int(lead_id),
            "airtable_record_id": None,
        }
    composed_note = compose_lead_notes_text(conn, lead)
    if composed_note:
        lead["note"] = composed_note

    if client is None:
        client = AirtableRestClient()
    table_name = getattr(client, "table_name", None) or DEFAULT_TABLE_NAME

    fields = map_lead_to_airtable_fields(lead)
    rec_id = (lead.get("airtable_record_id") or "").strip() or None

    if rec_id:
        if remote_record is not None and _airtable_fields_match_remote(
            fields,
            remote_record.get("fields") or {},
            lead=lead,
        ):
            now = utc_now()
            airtable_st = fields.get("Status") or status_to_airtable(lead.get("status"))
            _mark_lead_synced(
                conn,
                int(lead_id),
                airtable_record_id=rec_id,
                airtable_status=airtable_st,
                synced_at=now,
            )
            conn.commit()
            return {
                "ok": True,
                "action": "unchanged",
                "lead_id": int(lead_id),
                "airtable_record_id": rec_id,
                "fields": fields,
                "record": remote_record,
            }
        remote_rec = client.update_record(table_name, rec_id, fields, typecast=True)
        action = "updated"
    else:
        matched_remote = _find_remote_airtable_record(
            client, table_name, lead, conn=conn, remote_index=remote_index
        )
        if matched_remote and matched_remote.get("id"):
            rec_id = str(matched_remote["id"])
            if _airtable_fields_match_remote(
                fields,
                matched_remote.get("fields") or {},
                lead=lead,
            ):
                if remote_index is not None:
                    remote_index["claimed"].add(rec_id)
                now = utc_now()
                airtable_st = fields.get("Status") or status_to_airtable(lead.get("status"))
                _mark_lead_synced(
                    conn,
                    int(lead_id),
                    airtable_record_id=rec_id,
                    airtable_status=airtable_st,
                    synced_at=now,
                )
                conn.commit()
                return {
                    "ok": True,
                    "action": "unchanged",
                    "lead_id": int(lead_id),
                    "airtable_record_id": rec_id,
                    "fields": fields,
                    "record": matched_remote,
                }
            remote_rec = client.update_record(table_name, rec_id, fields, typecast=True)
            action = "updated"
        else:
            remote_rec = client.create_record(table_name, fields, typecast=True)
            rec_id = str(remote_rec.get("id") or "").strip() or None
            action = "created"

    if rec_id and remote_index is not None:
        remote_index["claimed"].add(rec_id)
        u_clean = _clean_username(lead.get("username"))
        if u_clean:
            remote_index["by_username"].setdefault(u_clean.casefold(), remote_rec)
        p_digits = re.sub(r"\D", "", str(lead.get("phone") or ""))[-15:]
        if len(p_digits) >= 7:
            remote_index["by_phone"].setdefault(p_digits, remote_rec)

    now = utc_now()
    airtable_st = fields.get("Status") or status_to_airtable(lead.get("status"))
    _mark_lead_synced(
        conn,
        int(lead_id),
        airtable_record_id=rec_id,
        airtable_status=airtable_st,
        synced_at=now,
    )
    record_lead_event(
        conn,
        int(lead_id),
        "airtable_synced",
        f"Отправлен в Airtable ({airtable_st})",
        {
            "airtable_record_id": rec_id,
            "airtable_status": airtable_st,
            "direction": "push",
            "action": action,
        },
        created_at=now,
    )
    conn.commit()
    return {
        "ok": True,
        "action": action,
        "lead_id": int(lead_id),
        "airtable_record_id": rec_id,
        "fields": fields,
        "record": remote_rec,
    }


def push_calendar_date_to_airtable(
    conn: sqlite3.Connection,
    *,
    item_kind: str,
    item_id: int,
    new_date: str,
    client: Any = None,
) -> dict[str, Any]:
    _ensure_dirty_tracking_trigger(conn)
    clean_date = _clean_date(new_date)
    if not clean_date:
        raise ValueError("Укажите корректную дату YYYY-MM-DD")

    kind = str(item_kind or "").strip().lower()
    now = utc_now()

    if kind in ("lead_followup", "followup", "lead"):
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (int(item_id),)).fetchone()
        if row is None:
            raise LookupError("lead")
        lead = as_dict(row)
        conn.execute(
            "UPDATE leads SET next_follow_up = ?, updated_at = ? WHERE id = ?",
            (clean_date, now, int(item_id)),
        )
        rec_id = (lead.get("airtable_record_id") or "").strip() or None
        pushed = False
        if rec_id and not _is_db_lead_airtable_excluded(conn, lead):
            if client is None:
                client = AirtableRestClient()
            table_name = getattr(client, "table_name", None) or DEFAULT_TABLE_NAME
            client.update_record(
                table_name,
                rec_id,
                {"Next Follow-up": clean_date},
                typecast=True,
            )
            _mark_lead_synced(
                conn,
                int(item_id),
                airtable_record_id=rec_id,
                airtable_status=lead.get("airtable_status") or status_to_airtable(lead.get("status")),
                synced_at=now,
            )
            pushed = True
        conn.commit()
        return {
            "ok": True,
            "item_kind": "lead_followup",
            "item_id": int(item_id),
            "new_date": clean_date,
            "external_id": rec_id,
            "pushed": pushed,
        }

    ev_row = conn.execute(
        "SELECT * FROM calendar_events WHERE id = ?",
        (int(item_id),),
    ).fetchone()
    if ev_row is None:
        raise LookupError("calendar_event")
    ev = as_dict(ev_row)
    source = str(ev.get("source") or "").strip().lower()
    ext_id = (ev.get("external_id") or "").strip() or None

    conn.execute(
        "UPDATE calendar_events SET start_at = ?, updated_at = ? WHERE id = ?",
        (clean_date, now, int(item_id)),
    )

    resolved_kind = kind
    if resolved_kind not in ("airtable_task", "airtable_project"):
        if source in ("airtable_task", "airtable_project"):
            resolved_kind = source
        elif ev.get("event_type") == "task_deadline":
            resolved_kind = "airtable_task"
        elif ev.get("event_type") == "project_deadline":
            resolved_kind = "airtable_project"

    pushed = False
    if ext_id and resolved_kind == "airtable_task":
        if client is None:
            client = AirtableRestClient()
        client.update_record(
            TASKS_TABLE_NAME,
            ext_id,
            {"Due Date": clean_date},
            typecast=True,
        )
        pushed = True
    elif ext_id and resolved_kind == "airtable_project":
        if client is None:
            client = AirtableRestClient()
        client.update_record(
            PROJECTS_TABLE_NAME,
            ext_id,
            {"End Date": clean_date},
            typecast=True,
        )
        pushed = True

    conn.commit()
    return {
        "ok": True,
        "item_kind": resolved_kind,
        "item_id": int(item_id),
        "new_date": clean_date,
        "external_id": ext_id,
        "pushed": pushed,
    }


def sync_airtable(
    conn: sqlite3.Connection,
    *,
    direction: str = "both",
    client: Any = None,
) -> dict[str, Any]:
    norm_dir = str(direction or "both").strip().lower()
    if norm_dir not in ("both", "pull", "push"):
        raise ValueError("direction должен быть 'both', 'pull' или 'push'")

    _ensure_dirty_tracking_trigger(conn)
    stages = ensure_airtable_pipeline_stages(conn)
    if client is None:
        api_key, base_id, table_name = _resolve_credentials(conn=conn)
        client = AirtableRestClient(api_key=api_key, base_id=base_id, table_name=table_name)

    pulled_leads = 0
    created_in_crm = 0
    updated_in_crm = 0
    pushed_to_airtable = 0
    synced_tasks = 0
    synced_projects = 0

    # Push STRICTLY BEFORE pull so new local leads receive airtable_record_id and dirty edits win
    table_name_for_sync = getattr(client, "table_name", None) or DEFAULT_TABLE_NAME
    preloaded_records: list[dict[str, Any]] | None = None
    if norm_dir in ("both", "push"):
        dirty_rows = _select_airtable_push_candidates(conn)
        remote_index: dict[str, Any] | None = None
        remote_by_id: dict[str, dict[str, Any]] = {}
        if dirty_rows or norm_dir == "both":
            try:
                listed = client.list_records(table_name_for_sync)
                if isinstance(listed, list):
                    preloaded_records = listed
            except Exception:
                preloaded_records = None
        if preloaded_records is not None:
            for r_obj in preloaded_records:
                if isinstance(r_obj, dict) and str(r_obj.get("id") or "").strip():
                    remote_by_id[str(r_obj["id"]).strip()] = r_obj
            if any(not str(r.get("airtable_record_id") or "").strip() for r in dirty_rows):
                remote_index = _build_remote_airtable_index(conn, preloaded_records)
        elif any(not str(r.get("airtable_record_id") or "").strip() for r in dirty_rows):
            remote_index = _build_remote_airtable_index(conn, [])
        for r in dirty_rows:
            r_id = str(r.get("airtable_record_id") or "").strip()
            push_res = push_lead_to_airtable(
                conn,
                int(r["id"]),
                client=client,
                remote_index=remote_index,
                remote_record=remote_by_id.get(r_id) if r_id else None,
            )
            if push_res.get("action") in ("created", "updated"):
                pushed_to_airtable += 1

    if norm_dir in ("both", "pull"):
        pull_res = pull_from_airtable(
            conn,
            client=client,
            preserve_dirty=(norm_dir == "both"),
            preloaded_records=preloaded_records if pushed_to_airtable == 0 else None,
        )
        pulled_leads = int(pull_res.get("pulled_leads") or 0)
        created_in_crm = int(pull_res.get("created_in_crm") or 0)
        updated_in_crm = int(pull_res.get("updated_in_crm") or 0)
        synced_tasks = int(pull_res.get("synced_tasks") or 0)
        synced_projects = int(pull_res.get("synced_projects") or 0)

    synced_at = utc_now()
    summary = {
        "ok": True,
        "direction": norm_dir,
        "pulled_leads": pulled_leads,
        "created_in_crm": created_in_crm,
        "updated_in_crm": updated_in_crm,
        "pushed_to_airtable": pushed_to_airtable,
        "synced_tasks": synced_tasks,
        "synced_projects": synced_projects,
        "stages": stages,
        "synced_at": synced_at,
    }
    conn.execute(
        """
        INSERT INTO kv_settings (key, value, updated_at)
        VALUES ('airtable_last_sync', ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at = excluded.updated_at
        """,
        (json.dumps(summary, ensure_ascii=False), synced_at),
    )
    conn.commit()
    return summary
