import asyncio
import base64
import hashlib
import hmac
import importlib
import importlib.util
import inspect
import json
import logging
import mimetypes
import os
import re
import signal
import sqlite3
import threading
import time
import urllib.parse
import uuid
import zlib
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as _email_default_policy
from pathlib import Path
from typing import Any

_runtime_logger = logging.getLogger("crmtg.runtime")

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict

from app.accounts import (
    check_all_accounts,
    confirm_login,
    confirm_password,
    delete_account,
    import_session_accounts,
    list_accounts,
    purge_dead_accounts,
    reconnect_account,
    record_account_health_transition,
    restore_disk_sessions,
    set_daily_limit,
    start_login,
    update_account_settings,
)
from app.accounts import _load as load_account
import app.inbox as _inbox_mod
import app.outreach as _outreach_mod
from app.runtime_config import (
    is_ephemeral_runtime,
    is_vps_runtime,
    should_skip_dotenv,
)
from app.db import (
    INBOX_MEDIA_DIR,
    ROOT,
    UNQUALIFIED_STATUS_ALIASES,
    ThreadSafeConnection,
    as_dict,
    connect,
    create_pipeline_stage,
    ensure_enrichment_ledger_table,
    get_table_columns,
    get_thread_readonly_conn,
    init_db,
    is_waiting_our_answer,
    list_enrichment_spend_summary,
    list_pipeline_stages,
    locked_conn,
    sql_norm_tg_username_expr,
    update_pipeline_stage,
    utc_now,
    utc_today,
)
from app.funnel_analytics import (
    apply_read_outbox_update,
    ensure_funnel_columns,
    get_outreach_funnel,
    sync_dialog_read_receipts,
)
from app.inbox import (
    _filter_crm_only_rows,
    _is_vacancy_campaign_meta,
    _load_dialog_public,
    _person_is_crm_relevant,
    _query_inbox_rows,
    _resolve_dialog_and_peer,
    apply_incoming,
    clean_tg_username_lookup,
    delete_dialog_message_action,
    edit_dialog_message,
    ensure_playable_voice_wav,
    forward_dialog_message,
    get_dialog_avatar_with_cache,
    get_inbox_counts,
    get_thread,
    get_workspace_total_dialogs,
    is_public_avatar_fetch_enabled,
    list_inbox,
    list_messages,
    list_unified_inbox,
    mark_dialog_read,
    mark_dialog_unread,
    open_dialog_by_lead,
    pin_dialog_message_action,
    react_dialog_message,
    remember_dialogs,
    repair_dialog_last_from_peer_drift,
    send_dialog_media,
    send_reply,
    start_direct_dialog,
    stop_avatar_warm_tasks,
    sync_inbox,
    transcribe_dialog_message_action,
    warm_recent_dialog_avatars,
)
from app.folders import list_folders, pull_folders, sync_all_folders, sync_folder, update_folder
from app.leads import (
    add_lead_from_dialog,
    create_lead,
    get_client_full_profile,
    get_lead,
    lead_card,
    search_leads,
    search_leads_windowed,
    update_lead,
    upsert_peer_profile,
)
from app.notes import add_note
from app.outreach import (
    create_campaign,
    delete_campaign,
    enroll_leads_from_crm,
    get_autopilot_status,
    get_campaign,
    get_outreach_schedule,
    import_campaign_csv,
    list_campaigns,
    preview_campaign_csv,
    preview_outreach_batch,
    run_autopilot_tick,
    run_campaign_batch,
    set_autopilot_enabled,
    update_campaign,
    update_outreach_schedule,
)
from app.properties import (
    create_property_def,
    delete_property_def,
    list_property_defs,
    set_lead_property,
)
from app.bot_login import (
    _answer_callback_safe,
    apply_bot_update,
    handle_bot_reply_to_lead,
    handle_send_draft_callback,
    operator_status,
    poll_bot_login,
)
from app.digest import (
    _norm_ts,
    apply_digest_callback,
    build_outreach_period_report,
    callback_data_from_update,
    forward_urgent_notification_to_bot,
    get_bot_reply_draft,
    is_closed_lead_status,
    is_ineligible_reply_notify_peer,
    list_bot_reply_drafts,
    resolve_colleague_bot_credentials,
    send_morning_digest,
    send_outreach_period_report,
    send_sla_breach_alerts,
)
from app.media_pipeline import build_range_response
from app.reminders import complete_reminder, create_reminder, list_reminders, postpone_reminder
from app.tasks import create_task, set_task_done
from app.telegram_gateway import GatewayError, TelethonGateway, listening_event
from app.tg_interactions import (
    _ensure_v7_schema,
    compute_vlad_queue_counts,
    create_internal_note,
    dialog_matches_vlad_queue,
    enrich_lead_profile,
    execute_video_macro,
    list_dialog_presence,
    list_internal_notes,
    list_media_snippets,
    list_notifications,
    mark_notification_read,
    set_dialog_chat_state,
    upsert_dialog_presence,
)
from app.snippets import create_snippet, delete_snippet, list_snippets
from app.analytics import (
    get_analytics_summary,
    get_deep_outreach_bucket,
    get_leadgen_daily_analytics,
)

from app.static_assets import compute_static_asset_version

BASE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


def _compute_static_asset_version() -> str:
    return compute_static_asset_version(BASE)


def _load_hygiene_module():
    return importlib.import_module("app.hygiene")


def _heal_crm_hygiene_safe(conn) -> dict:
    if conn is None:
        return {
            "quarantined_recipients": 0,
            "quarantined_leads": 0,
            "sanitized_leads": 0,
        }
    return _load_hygiene_module().heal_crm_hygiene(conn)


def _audit_crm_hygiene_safe(conn) -> dict:
    return _load_hygiene_module().audit_crm_hygiene(conn)


def _audit_server_leadgen_readiness_safe(
    conn, *, enforce_vps_checks: bool | None = None
) -> dict:
    hygiene_mod = _load_hygiene_module()
    if enforce_vps_checks is None:
        return hygiene_mod.audit_server_leadgen_readiness(conn)
    return hygiene_mod.audit_server_leadgen_readiness(
        conn, enforce_vps_checks=enforce_vps_checks
    )

KEYS_DETAIL = "Нужны ключи TG_API_ID и TG_API_HASH с https://my.telegram.org/apps"


def load_env_file() -> None:
    if should_skip_dotenv():
        return
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class StartIn(BaseModel):
    phone: str = ""
    proxy_url: str | None = None
    proxy: str | None = None
    access_scope: str | None = None
    access: str | None = None
    provider: str = "telegram"
    auth_mode: str = "code"


class AccountSettingsPatch(BaseModel):
    proxy_url: str | None = None
    access_scope: str | None = None
    daily_limit: int | None = None


class OutreachScheduleIn(BaseModel):
    timezone: str = "UTC"
    days: dict
    autopilot_enabled: bool | None = None


class OutreachAutopilotIn(BaseModel):
    enabled: bool
    activate_drafts: bool = False


class OutreachAutopilotTickIn(BaseModel):
    max_send_per_campaign: int = 1
    respect_delays: bool = True
    force: bool = False



class OpenByLeadIn(BaseModel):
    lead_id: int | None = None
    account_id: int | None = None
    telegram_user_id: int | None = None
    username: str | None = None
    phone: str | None = None
    name: str | None = None


class StartDirectDialogIn(BaseModel):
    handle: str
    account_id: int | None = None
    name: str | None = None


class SwitchAccountIn(BaseModel):
    dialog_id: int | None = None
    lead_id: int | None = None
    peer_id: int | None = None
    username: str | None = None
    target_account_id: int


class AiDraftIn(BaseModel):
    mode: str = "draft"


class SendSnoozeIn(BaseModel):
    text: str
    snooze_hours: int | None = None
    snoozeHours: int | None = None
    snooze_cancel_on_reply: bool = True
    reply_to: int | None = None
    reply_to_msg_id: int | None = None


_VALID_AI_DRAFT_MODES = frozenset({"draft", "the_go", "price_deflect", "calm_bump"})


def _wave_c_module_unavailable(module_name: str, feature: str) -> JSONResponse:
    return JSONResponse(
        {
            "ok": False,
            "error": "module_unavailable",
            "module": module_name,
            "detail": f"Optional Wave C module '{module_name}' ({feature}) is not installed",
        },
        status_code=501,
    )


def _verify_webhook_hmac_or_raise(
    request: Request,
    raw_body: bytes,
    *,
    env_var: str,
    signature_headers: tuple[str, ...],
) -> None:
    """Authenticate external webhooks strictly via HMAC-SHA256 (never raw secret fallback)."""
    from app.security import has_valid_mcp_api_key, is_auth_enforced

    expected = os.getenv(env_var, "").strip()
    if expected:
        if has_valid_mcp_api_key(request):
            return
        candidates = [
            val
            for val in (
                str(request.headers.get(h) or "").strip() for h in signature_headers
            )
            if val
        ]
        if not candidates:
            raise HTTPException(
                status_code=401,
                detail=f"Отсутствует HMAC-подпись webhook ({env_var})",
            )
        expected_hmac = hmac.new(
            expected.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
        for prov in candidates:
            sig_clean = prov.strip()
            if sig_clean.lower().startswith("sha256="):
                sig_clean = sig_clean[7:].strip()
            if (
                len(sig_clean) == 64
                and all(ch in "0123456789abcdefABCDEF" for ch in sig_clean)
                and hmac.compare_digest(
                    sig_clean.lower().encode("utf-8"),
                    expected_hmac.encode("utf-8"),
                )
            ):
                return
        raise HTTPException(
            status_code=401,
            detail=f"Неверная HMAC-подпись webhook ({env_var})",
        )

    allow_unconfigured = os.getenv(
        "CRMTG_ALLOW_UNCONFIGURED_WEBHOOKS", ""
    ).strip().lower() in ("1", "true", "yes")
    if is_auth_enforced() and not allow_unconfigured:
        raise HTTPException(
            status_code=503,
            detail=f"Webhook секрет {env_var} не настроен на сервере",
        )
    client_host = (request.client.host or "").strip() if request.client else ""
    if not allow_unconfigured and client_host not in ("127.0.0.1", "::1", "testclient"):
        raise HTTPException(
            status_code=503,
            detail=f"Webhook секрет {env_var} не настроен на сервере",
        )


def _apply_dialog_lead_snooze(
    conn: sqlite3.Connection,
    dialog_id: int,
    snooze_hours: int = 48,
) -> dict[str, Any]:
    """Set leads.snooze_until + snooze_cancel_on_reply=1 for the lead linked to dialog_id."""
    did = int(dialog_id)
    dlg_row = conn.execute("SELECT * FROM dialogs WHERE id = ?", (did,)).fetchone()
    if dlg_row is None:
        raise LookupError("dialog")
    dlg = as_dict(dlg_row)

    lead_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    if "snooze_until" not in lead_cols:
        conn.execute("ALTER TABLE leads ADD COLUMN snooze_until TEXT")
    if "snooze_cancel_on_reply" not in lead_cols:
        conn.execute("ALTER TABLE leads ADD COLUMN snooze_cancel_on_reply INTEGER DEFAULT 1")

    lead_id = dlg.get("lead_id")
    if lead_id is None:
        lrow = conn.execute(
            "SELECT id FROM leads WHERE dialog_id = ? ORDER BY id LIMIT 1",
            (did,),
        ).fetchone()
        if lrow is not None:
            lead_id = int(lrow["id"])
    if lead_id is None and dlg.get("username"):
        clean_u = clean_tg_username_lookup(dlg.get("username"))
        if clean_u:
            lrow = conn.execute(
                f"SELECT id FROM leads WHERE {sql_norm_tg_username_expr('username')} = ? ORDER BY id LIMIT 1",
                (clean_u,),
            ).fetchone()
            if lrow is not None:
                lead_id = int(lrow["id"])
    if lead_id is None and dlg.get("peer_id") is not None:
        lrow = conn.execute(
            "SELECT id FROM leads WHERE telegram_user_id = ? ORDER BY id LIMIT 1",
            (int(dlg["peer_id"]),),
        ).fetchone()
        if lrow is not None:
            lead_id = int(lrow["id"])

    hours = max(0, int(snooze_hours))
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S")
    snooze_until = (
        (now_dt + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
        if hours > 0
        else None
    )

    if lead_id is not None:
        conn.execute(
            """
            UPDATE leads
            SET snooze_until = ?,
                snooze_cancel_on_reply = 1,
                updated_at = ?
            WHERE id = ?
            """,
            (snooze_until, now_iso, int(lead_id)),
        )
        try:
            from app.inbox import _record_lead_event_safe

            _record_lead_event_safe(
                conn,
                lead_id=int(lead_id),
                event_type="send_and_snooze",
                title=f"Отправлено с напоминанием через {hours}ч",
                meta={
                    "dialog_id": did,
                    "snooze_hours": hours,
                    "snooze_until": snooze_until,
                    "snooze_cancel_on_reply": 1,
                },
                now=now_iso,
            )
        except sqlite3.Error as ev_exc:
            _runtime_logger.debug("send_and_snooze event skipped for lead %s: %s", lead_id, ev_exc)
        conn.commit()

    return {
        "dialog_id": did,
        "lead_id": int(lead_id) if lead_id is not None else None,
        "snooze_hours": hours,
        "snooze_until": snooze_until,
        "snooze_cancel_on_reply": 1,
    }


class InboxSyncIn(BaseModel):
    account_id: int | None = None
    crm_only: bool = False


class TgCredentialsIn(BaseModel):
    api_id: str | int
    api_hash: str


class CodeIn(BaseModel):
    code: str


class PasswordIn(BaseModel):
    password: str


class LeadIn(BaseModel):
    account_id: int | None = None
    telegram_user_id: int | None = None
    username: str | None = None
    name: str | None = None
    phone: str | None = None
    status: str = "new"
    note: str | None = None
    next_step: str | None = None
    description: str | None = None
    email: str | None = None
    url: str | None = None
    provider: str | None = None
    amount: int | float | str | None = 0
    currency: str | None = "USD"
    company: str | None = None
    niche: str | None = None
    offer_type: list[str] | str | None = None
    offer_details: str | None = None
    monthly_value: int | float | str | None = 0
    lead_source: str | None = None
    next_follow_up: str | None = None
    last_contacted: str | None = None
    airtable_record_id: str | None = None
    video_status: str | None = None
    videos_sent_at: str | None = None
    who_is_summary: str | None = None
    snooze_until: str | None = None
    snooze_cancel_on_reply: int | bool | None = None


class LeadPatch(BaseModel):
    status: str | None = None
    note: str | None = None
    next_step: str | None = None
    name: str | None = None
    username: str | None = None
    phone: str | None = None
    description: str | None = None
    email: str | None = None
    url: str | None = None
    folder_id: int | None = None
    provider: str | None = None
    amount: int | float | str | None = None
    currency: str | None = None
    company: str | None = None
    niche: str | None = None
    offer_type: list[str] | str | None = None
    offer_details: str | None = None
    monthly_value: int | float | str | None = None
    lead_source: str | None = None
    next_follow_up: str | None = None
    last_contacted: str | None = None
    airtable_record_id: str | None = None
    video_status: str | None = None
    videos_sent_at: str | None = None
    who_is_summary: str | None = None
    snooze_until: str | None = None
    snooze_cancel_on_reply: int | bool | None = None


class PipelineStageIn(BaseModel):
    key: str | None = None
    label: str
    position: int | None = None
    color: str | None = None


class PipelineStagePatch(BaseModel):
    label: str | None = None
    position: int | None = None
    color: str | None = None


class FolderPullIn(BaseModel):
    account_id: int


class FolderPatch(BaseModel):
    sync_enabled: bool


class ReminderIn(BaseModel):
    lead_id: int
    due_at: str
    text: str


class PostponeIn(BaseModel):
    due_at: str


class DigestCallbackIn(BaseModel):
    data: str


class OutreachReportSendIn(BaseModel):
    period: str = "7d"
    title: str | None = None


class MessageIn(BaseModel):
    text: str
    reply_to: int | None = None
    reply_to_msg_id: int | None = None
    schedule_date: str | None = None


class MessageEditIn(BaseModel):
    text: str


class MediaSendIn(BaseModel):
    media_type: str = "document"
    filename: str = "attachment.bin"
    mime_type: str = ""
    data_base64: str = ""
    caption: str = ""
    duration: int | None = None
    reply_to: int | None = None
    reply_to_msg_id: int | None = None
    schedule_date: str | None = None


class ReactionIn(BaseModel):
    emoji: str | None = None


class ForwardIn(BaseModel):
    target_dialog_id: int | None = None
    to_dialog_id: int | None = None


class PinIn(BaseModel):
    unpin: bool | None = None
    pinned: bool | None = None


class TypingIn(BaseModel):
    action: str = "typing"


class PresenceIn(BaseModel):
    action: str = "viewing"
    user_name: str | None = None


class ChatStateIn(BaseModel):
    pinned: bool | int | None = None
    is_pinned_chat: bool | int | None = None
    muted: bool | int | None = None
    archived: bool | int | None = None


class InternalNoteIn(BaseModel):
    body: str
    mentions: list[str] | None = None
    author_user: str | None = None


class VideoMacroIn(BaseModel):
    snooze_hours: int = 24
    dialog_id: int | None = None


class NotificationReadIn(BaseModel):
    id: int | None = None
    notification_id: int | None = None


def _resolve_crm_actor(request: Request, fallback: str = "Влад") -> str:
    try:
        from app.crm_auth import resolve_request_crm_user

        with locked_conn(request.app.state.conn):
            user = resolve_request_crm_user(request.app.state.conn, request)
        if isinstance(user, dict):
            name = str(user.get("display_name") or user.get("username") or "").strip()
            if name:
                return name
    except Exception as exc:
        _runtime_logger.debug("_resolve_crm_actor skipped: %s", exc)
    return fallback


def _parse_multipart_payload(content_type: str, raw_body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, str, bytes]]]:
    """Parse multipart/form-data without requiring python-multipart."""
    header_bytes = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n"
    ).encode("latin-1", errors="replace")
    msg = BytesParser(policy=_email_default_policy).parsebytes(header_bytes + raw_body)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, str, bytes]] = {}
    if not msg.is_multipart():
        return fields, files
    for part in msg.iter_parts():
        field_name = part.get_param("name", header="content-disposition")
        if not field_name:
            continue
        filename = part.get_param("filename", header="content-disposition")
        if isinstance(filename, tuple):
            charset, _lang, raw_fn = filename
            if isinstance(raw_fn, bytes):
                filename = raw_fn.decode(charset or "utf-8", errors="replace")
            else:
                filename = str(raw_fn or "")
        elif isinstance(filename, str):
            try:
                decoded_utf8 = filename.encode("latin-1").decode("utf-8")
                if decoded_utf8 != filename:
                    filename = decoded_utf8
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
        payload = part.get_payload(decode=True)
        if payload is None:
            raw_val = part.get_payload()
            payload = raw_val.encode("utf-8") if isinstance(raw_val, str) else b""
        if filename is not None:
            part_mime = str(part.get_content_type() or "")
            files[str(field_name)] = (str(filename), part_mime, bytes(payload))
        else:
            fields[str(field_name)] = bytes(payload).decode("utf-8", errors="replace")
    return fields, files


class NoteIn(BaseModel):
    body: str


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str


class TaskDoneIn(BaseModel):
    done: bool = True


class PropertyDefIn(BaseModel):
    name: str
    type: str
    object_type: str = "lead"


class PropertyValueIn(BaseModel):
    value: str | None = None


class AccountLimitPatch(BaseModel):
    daily_limit: int


class CampaignStepIn(BaseModel):
    step_order: int = 1
    delay_hours: int = 0
    template_text: str


class CampaignIn(BaseModel):
    name: str
    account_id: int | None = None
    account_ids: list[int] | None = None
    daily_limit: int = 20
    status: str | None = None
    steps: list[dict] | None = None
    leadgen_enabled: bool | None = None
    leadgen_daily_quota: int | None = None
    leadgen_sources: list[str] | None = None


CampaignCreateIn = CampaignIn


class CampaignUpdateIn(BaseModel):
    name: str | None = None
    account_id: int | None = None
    account_ids: list[int] | None = None
    daily_limit: int | None = None
    status: str | None = None
    steps: list[dict] | None = None
    leadgen_enabled: bool | None = None
    leadgen_daily_quota: int | None = None
    leadgen_sources: list[str] | None = None


class CampaignCsvIn(BaseModel):
    csv_text: str
    column_mapping: dict[str, str] | None = None


class CampaignFromLeadsIn(BaseModel):
    lead_ids: list[int] | None = None
    status: str | None = None
    folder_id: int | None = None


class CampaignRunIn(BaseModel):
    max_send: int | None = None
    respect_delays: bool = False
    dry_run: bool = False


class MarkManualSentIn(BaseModel):
    status: str | None = None
    note: str | None = None
    last_contacted: str | None = None


_LEGACY_CREATOROS_GUARD_RE = re.compile(r"\bCreator\s*OS\b|creatoros", re.IGNORECASE)
_TEMPLATE_KEY_ALIASES: dict[str, str] = {
    "step1": "step1",
    "step1_text": "step1",
    "step2": "step2",
    "step2_text": "step2",
    "step3": "step3",
    "step3_text": "step3",
    "system_prompt": "system_prompt",
    "editable_prompt_override": "system_prompt",
    "prompt_override": "system_prompt",
    "showcase_url": "showcase_url",
}


def _parse_segment_filter(segment: str | None) -> set[str]:
    items = {s.strip().lower() for s in str(segment or "").split(",") if s.strip()}
    items.discard("all")
    return items


def _normalize_lead_v2_fields(lead: dict) -> dict:
    lead["segment"] = str(lead.get("segment") or "b2b").strip().lower() or "b2b"
    lead["language"] = str(lead.get("language") or "en").strip().lower() or "en"
    raw_excl = lead.get("exclude_from_airtable")
    try:
        lead["exclude_from_airtable"] = int(raw_excl) if raw_excl is not None else 0
    except (TypeError, ValueError):
        lead["exclude_from_airtable"] = 0
    raw_pool = lead.get("pool_usd")
    if raw_pool is not None and raw_pool != "":
        try:
            lead["pool_usd"] = int(float(raw_pool))
        except (TypeError, ValueError):
            lead["pool_usd"] = None
    else:
        lead["pool_usd"] = None
    lead["manual_action_url"] = lead.get("manual_action_url") or None
    lead["manual_draft_text"] = lead.get("manual_draft_text") or None
    return lead


def _list_manual_queue_leads(
    conn: sqlite3.Connection,
    *,
    segment: str,
    language: str | None = None,
    q: str = "",
    limit: int = 200,
) -> list[dict]:
    clean_seg = str(segment or "").strip().lower()
    clauses = [
        "lower(trim(COALESCE(segment, ''))) = ?",
        "lower(trim(COALESCE(status, 'new'))) IN ('new', 'pending', 'open')",
        "(last_contacted IS NULL OR trim(last_contacted) = '')",
    ]
    params: list = [clean_seg]
    clean_lang = str(language or "").strip().lower()
    if clean_lang:
        clauses.append("lower(trim(COALESCE(language, 'en'))) = ?")
        params.append(clean_lang)

    eff_limit = max(1, min(1000, int(limit or 200)))
    sql = f"""
        SELECT id, name, company, segment, language, company_domain, pool_usd,
               manual_action_url, manual_draft_text, status, created_at,
               updated_at, last_contacted, username, phone, email, url,
               lead_source, niche, exclude_from_airtable
        FROM leads
        WHERE {' AND '.join(clauses)}
        ORDER BY COALESCE(pool_usd, 0) DESC, created_at DESC, id DESC
        LIMIT ?
    """
    params.append(eff_limit)
    rows = conn.execute(sql, params).fetchall()
    items: list[dict] = []
    needle = str(q or "").strip().lower()
    for r in rows:
        item = as_dict(r)
        if not item:
            continue
        _normalize_lead_v2_fields(item)
        if needle:
            blob = " ".join(
                str(item.get(k) or "")
                for k in (
                    "name",
                    "company",
                    "company_domain",
                    "manual_action_url",
                    "manual_draft_text",
                    "lead_source",
                    "niche",
                    "username",
                    "phone",
                    "email",
                )
            ).lower()
            if needle not in blob:
                continue
        items.append(item)
    return items


def _mark_manual_sent_tx(
    conn: sqlite3.Connection,
    lead_id: int,
    *,
    requested_status: str | None = None,
    note: str | None = None,
    last_contacted: str | None = None,
) -> dict:
    from app.events import list_lead_events, record_lead_event

    row = conn.execute(
        "SELECT id, status, segment, manual_action_url FROM leads WHERE id = ?",
        (int(lead_id),),
    ).fetchone()
    if row is None:
        raise LookupError("lead")

    current_status = str(row["status"] or "new").strip().lower()
    segment = str(row["segment"] or "b2b").strip().lower() or "b2b"
    clean_req_status = str(requested_status or "").strip()
    if clean_req_status:
        target_status = clean_req_status
    elif current_status in ("new", "pending", "open", ""):
        target_status = "waiting"
    else:
        target_status = current_status

    contacted_at = str(last_contacted or "").strip() or utc_now()
    patch_fields: dict[str, object] = {
        "status": target_status,
        "last_contacted": contacted_at,
    }
    if note is not None:
        patch_fields["note"] = note

    updated = update_lead(conn, int(lead_id), **patch_fields)
    record_lead_event(
        conn,
        int(lead_id),
        "manual_queue_sent",
        f"Отправлено вручную ({segment})",
        {
            "segment": segment,
            "status": updated.get("status"),
            "last_contacted": updated.get("last_contacted"),
            "manual_action_url": row["manual_action_url"],
        },
        created_at=contacted_at,
        commit=True,
    )
    updated["events"] = list_lead_events(conn, int(lead_id))
    return _normalize_lead_v2_fields(updated)


def _enrich_and_filter_inbox_result(
    conn: sqlite3.Connection,
    result,
    segment_filter: set[str],
    *,
    limit: int | None = None,
    queue: str | None = None,
    folder_id: int | None = None,
    compact: int = 0,
):
    dialogs = (
        list(result.get("dialogs") or result.get("items") or [])
        if isinstance(result, dict)
        else list(result)
    )
    lead_ids = sorted(
        {
            int(d["lead_id"])
            for d in dialogs
            if isinstance(d, dict) and d.get("lead_id") is not None
        }
    )
    lead_meta_by_id: dict[int, dict] = {}
    folder_names: dict[int, str] = {}
    if lead_ids:
        with locked_conn(conn):
            _ensure_v7_schema(conn)
            for frow in conn.execute("SELECT id, title FROM folders").fetchall():
                folder_names[int(frow["id"])] = str(frow["title"] or "")
            for start in range(0, len(lead_ids), 400):
                chunk = lead_ids[start : start + 400]
                ph = ",".join("?" for _ in chunk)
                for lrow in conn.execute(
                    f"""
                    SELECT id, segment, language, exclude_from_airtable,
                           pool_usd, manual_action_url, manual_draft_text,
                           amount, monthly_value, company, niche, folder_id,
                           video_status, videos_sent_at, who_is_summary, snooze_until
                    FROM leads
                    WHERE id IN ({ph})
                    """,
                    chunk,
                ).fetchall():
                    ld = as_dict(lrow)
                    if ld:
                        lead_meta_by_id[int(ld["id"])] = _normalize_lead_v2_fields(ld)

    for dlg in dialogs:
        if not isinstance(dlg, dict):
            continue
        lid = dlg.get("lead_id")
        lmeta = lead_meta_by_id.get(int(lid)) if lid is not None else None
        if lmeta is not None:
            dlg["segment"] = lmeta["segment"]
            dlg["language"] = lmeta["language"]
            dlg["exclude_from_airtable"] = lmeta["exclude_from_airtable"]
            dlg["pool_usd"] = lmeta["pool_usd"]
            dlg["manual_action_url"] = lmeta["manual_action_url"]
            dlg["manual_draft_text"] = lmeta["manual_draft_text"]
            dlg["video_status"] = lmeta.get("video_status") or dlg.get("video_status") or "none"
            dlg["videos_sent_at"] = lmeta.get("videos_sent_at") or dlg.get("videos_sent_at")
            dlg["who_is_summary"] = lmeta.get("who_is_summary") or dlg.get("who_is_summary")
            dlg["snooze_until"] = lmeta.get("snooze_until") or dlg.get("snooze_until")
            fid = lmeta.get("folder_id") if lmeta.get("folder_id") is not None else dlg.get("folder_id")
            dlg["folder_id"] = fid
            dlg["folder_name"] = folder_names.get(int(fid)) if fid is not None else dlg.get("folder_name")
            if dlg.get("lead_amount") is None and lmeta.get("amount") is not None:
                dlg["lead_amount"] = lmeta.get("amount")
            if dlg.get("monthly_value") is None and lmeta.get("monthly_value") is not None:
                dlg["monthly_value"] = lmeta.get("monthly_value")
            if dlg.get("lead_company") is None and lmeta.get("company"):
                dlg["lead_company"] = lmeta.get("company")
            if dlg.get("lead_niche") is None and lmeta.get("niche"):
                dlg["lead_niche"] = lmeta.get("niche")
        else:
            dlg["segment"] = None
            dlg["language"] = None
            dlg["exclude_from_airtable"] = 0
            dlg["pool_usd"] = None
            dlg["manual_action_url"] = None
            dlg["manual_draft_text"] = None
            dlg.setdefault("video_status", "none")

    queue_keys = (
        "all",
        "unread",
        "waiting_videos",
        "videos_sent",
        "videos_silent_24h",
        "whales",
        "archived",
    )
    queue_counts = {
        k: sum(1 for d in dialogs if isinstance(d, dict) and dialog_matches_vlad_queue(d, k))
        for k in queue_keys
    }

    clean_queue = str(queue or "").strip().lower()
    if segment_filter:
        dialogs = [
            d
            for d in dialogs
            if isinstance(d, dict)
            and str(d.get("segment") or "").strip().lower() in segment_filter
        ]
    if folder_id is not None:
        target_fid = int(folder_id)
        dialogs = [
            d
            for d in dialogs
            if isinstance(d, dict) and d.get("folder_id") is not None and int(d["folder_id"]) == target_fid
        ]
    if clean_queue:
        dialogs = [
            d
            for d in dialogs
            if isinstance(d, dict) and dialog_matches_vlad_queue(d, clean_queue)
        ]
    else:
        dialogs = [
            d
            for d in dialogs
            if isinstance(d, dict) and int(d.get("archived") or 0) != 1
        ]

    if limit is not None and int(limit) > 0:
        dialogs = dialogs[: int(limit)]

    if isinstance(result, dict):
        result["dialogs"] = dialogs
        if int(compact or 0) == 1:
            result.pop("items", None)
        else:
            result["items"] = dialogs
        result["queue_counts"] = queue_counts
        if segment_filter or not isinstance(result.get("counts"), dict):
            result["counts"] = {
                "waiting": sum(
                    1
                    for d in dialogs
                    if is_waiting_our_answer(
                        d.get("last_from_peer"),
                        d.get("lead_status"),
                        d.get("lead_airtable_status"),
                    )
                ),
                "our_turn": sum(
                    1
                    for d in dialogs
                    if int(d.get("last_from_peer") or 0) == 0
                    and not is_waiting_our_answer(
                        d.get("last_from_peer"),
                        d.get("lead_status"),
                        d.get("lead_airtable_status"),
                    )
                ),
                "unread": sum(1 for d in dialogs if int(d.get("unread_count") or 0) > 0),
                "groups": sum(1 for d in dialogs if int(d.get("is_group") or 0) == 1),
                "muted": sum(1 for d in dialogs if int(d.get("muted") or 0) == 1),
            }
        return result
    if limit is not None or segment_filter or clean_queue or folder_id is not None:
        return dialogs
    return result


def _parse_campaign_templates_json(raw: str | None) -> dict[str, str]:
    if not raw or not str(raw).strip():
        return {}
    try:
        parsed = json.loads(str(raw))
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, str] = {}
    for raw_k, raw_v in parsed.items():
        if not isinstance(raw_v, str) or not raw_v.strip():
            continue
        clean_k = str(raw_k).strip()
        canon_k = _TEMPLATE_KEY_ALIASES.get(clean_k, clean_k)
        out[canon_k] = raw_v.strip()
    return out


def _validate_and_normalize_campaign_templates(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise ValueError("Ожидается JSON-объект с шаблонами шагов")
    raw_templates = (
        payload["templates"]
        if set(payload.keys()) == {"templates"} and isinstance(payload["templates"], dict)
        else payload
    )
    normalized: dict[str, str] = {}
    for raw_key, raw_val in raw_templates.items():
        clean_key = str(raw_key or "").strip()
        if _LEGACY_CREATOROS_GUARD_RE.search(clean_key):
            raise ValueError("Запрещено использовать устаревший бренд CreatorOS в шаблоне")
        canon_key = _TEMPLATE_KEY_ALIASES.get(clean_key)
        if canon_key is None:
            raise ValueError(f"Недопустимый ключ шаблона: {clean_key}")
        if raw_val is None:
            continue
        if not isinstance(raw_val, str):
            raise ValueError(f"Поле '{clean_key}' должно быть строкой")
        if _LEGACY_CREATOROS_GUARD_RE.search(raw_val):
            raise ValueError("Запрещено использовать устаревший бренд CreatorOS в шаблоне")
        cleaned_val = raw_val.strip()
        if canon_key == "showcase_url" and cleaned_val:
            if any(ch.isspace() for ch in cleaned_val) or not cleaned_val.startswith(
                ("http://", "https://")
            ):
                raise ValueError("showcase_url должен начинаться с http:// или https://")
        if cleaned_val:
            normalized[canon_key] = cleaned_val
    return normalized


def _read_campaign_templates(conn: sqlite3.Connection, campaign_id: int) -> dict:
    row = conn.execute(
        "SELECT id, custom_step_templates_json FROM campaigns WHERE id = ?",
        (int(campaign_id),),
    ).fetchone()
    if row is None:
        raise LookupError("campaign")
    return {
        "ok": True,
        "campaign_id": int(campaign_id),
        "templates": _parse_campaign_templates_json(row["custom_step_templates_json"]),
    }


def _save_campaign_templates(
    conn: sqlite3.Connection, campaign_id: int, payload: object
) -> dict:
    row = conn.execute(
        "SELECT id, language FROM campaigns WHERE id = ?", (int(campaign_id),)
    ).fetchone()
    if row is None:
        raise LookupError("campaign")
    templates_dict = _validate_and_normalize_campaign_templates(payload)
    camp_lang = str(row["language"] or "").strip().lower()
    if camp_lang in ("ru", "en", "ar"):
        from app.outreach import _validate_template_text_language

        for step_key in ("step1", "step2", "step3"):
            if step_key in templates_dict:
                lang_err = _validate_template_text_language(
                    templates_dict[step_key], camp_lang, label=step_key
                )
                if lang_err:
                    raise ValueError(lang_err)
    serialized = json.dumps(templates_dict, ensure_ascii=False)
    conn.execute(
        "UPDATE campaigns SET custom_step_templates_json = ?, updated_at = ? WHERE id = ?",
        (serialized, utc_now(), int(campaign_id)),
    )
    conn.commit()
    return {
        "ok": True,
        "campaign_id": int(campaign_id),
        "templates": templates_dict,
    }


def _parse_iso_utc_safe(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _coerce_finite_float(val: object, default: float | None = None) -> float | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")):
        return default
    return num


def _load_enrichment_budget_db_snapshot(
    conn: sqlite3.Connection, eff_day: str
) -> dict:
    from app.leadgen_settings import get_leadgen_config
    from leadgen import budget_guard as budget_guard_mod

    ensure_enrichment_ledger_table(conn)
    summary = list_enrichment_spend_summary(conn, eff_day)
    cfg = get_leadgen_config(conn)
    enr = cfg.get("enrichment") if isinstance(cfg, dict) else {}
    if not isinstance(enr, dict):
        enr = {}

    daily_cap = _coerce_finite_float(
        enr.get("daily_budget_cap_usd"), budget_guard_mod.DEFAULT_DAILY_CAP_USD
    )
    if daily_cap is None or daily_cap < 0:
        daily_cap = budget_guard_mod.DEFAULT_DAILY_CAP_USD
    low_warn = _coerce_finite_float(
        enr.get("low_balance_warn_usd"), budget_guard_mod.DEFAULT_LOW_BALANCE_WARN_USD
    )
    if low_warn is None or low_warn < 0:
        low_warn = budget_guard_mod.DEFAULT_LOW_BALANCE_WARN_USD
    low_stop = _coerce_finite_float(
        enr.get("low_balance_stop_usd"), budget_guard_mod.DEFAULT_LOW_BALANCE_STOP_USD
    )
    if low_stop is None or low_stop < 0:
        low_stop = budget_guard_mod.DEFAULT_LOW_BALANCE_STOP_USD

    last_state_row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = 'budget_guard_last_state'"
    ).fetchone()
    last_state: dict = {}
    if last_state_row and last_state_row["value"]:
        try:
            parsed_state = json.loads(str(last_state_row["value"]))
            if isinstance(parsed_state, dict):
                last_state = parsed_state
        except (ValueError, TypeError):
            last_state = {}

    stop_key = f"budget_guard_low_balance_stop:{eff_day}"
    stop_row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?", (stop_key,)
    ).fetchone()
    kv_stop_reason = (
        str(stop_row["value"]).strip()
        if stop_row and stop_row["value"] is not None
        else ""
    )

    return {
        "day": eff_day,
        "summary": summary,
        "daily_cap_usd": float(daily_cap),
        "low_balance_warn_usd": float(low_warn),
        "low_balance_stop_usd": float(low_stop),
        "last_state": last_state,
        "kv_stop_reason": kv_stop_reason,
    }


def _try_cached_enrichment_balances(
    app_state,
    snapshot: dict,
    *,
    refresh: bool = False,
) -> tuple[float | None, float | None, bool]:
    if refresh:
        return None, None, False
    mem_cache = getattr(app_state, "_enrichment_balance_cache", None)
    if isinstance(mem_cache, dict):
        ts = _coerce_finite_float(mem_cache.get("ts"))
        if ts is not None and (time.monotonic() - ts) < 120.0:
            treg_c = _coerce_finite_float(mem_cache.get("treg"))
            monid_c = _coerce_finite_float(mem_cache.get("monid"))
            if treg_c is not None or monid_c is not None:
                return treg_c, monid_c, True

    last_state = snapshot.get("last_state") or {}
    if isinstance(last_state, dict) and last_state:
        updated_dt = _parse_iso_utc_safe(last_state.get("updated_at"))
        age_ok = (
            updated_dt is not None
            and (datetime.now(timezone.utc) - updated_dt).total_seconds() <= 300.0
        )
        treg_kv = _coerce_finite_float(last_state.get("treg_balance_usd"))
        monid_kv = _coerce_finite_float(last_state.get("monid_balance_usd"))
        if age_ok and (treg_kv is not None or monid_kv is not None):
            return treg_kv, monid_kv, True

    return None, None, False


def _call_fetch_live_balances(fetch_fn) -> tuple[float | None, float | None]:
    try:
        sig = inspect.signature(fetch_fn)
        has_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD or name == "timeout"
            for name, p in sig.parameters.items()
        )
    except (TypeError, ValueError):
        has_kw = False
    raw = fetch_fn(timeout=5) if has_kw else fetch_fn()
    if not isinstance(raw, (tuple, list)) or len(raw) != 2:
        return None, None
    return _coerce_finite_float(raw[0]), _coerce_finite_float(raw[1])


def _build_enrichment_budget_response(
    snapshot: dict,
    treg_bal: float | None,
    monid_bal: float | None,
    *,
    cached: bool,
) -> dict:
    summary = snapshot["summary"]
    spent_usd = float(summary.get("total_usd") or 0.0)
    daily_cap = float(snapshot["daily_cap_usd"])
    low_warn = float(snapshot["low_balance_warn_usd"])
    low_stop = float(snapshot["low_balance_stop_usd"])
    kv_stop_reason = str(snapshot.get("kv_stop_reason") or "").strip()

    stop_reasons: list[str] = []
    if treg_bal is not None and treg_bal < low_stop:
        stop_reasons.append(f"treg=${treg_bal:.2f} < ${low_stop:.2f}")
    if monid_bal is not None and monid_bal < low_stop:
        stop_reasons.append(f"monid=${monid_bal:.2f} < ${low_stop:.2f}")
    if treg_bal is None and monid_bal is None and kv_stop_reason:
        stop_reasons.append(kv_stop_reason)
    if daily_cap <= 0.0 or spent_usd >= daily_cap - 1e-9:
        stop_reasons.append(f"daily_cap=${spent_usd:.2f}/${daily_cap:.2f}")

    low_balance_warning = any(
        bal is not None and low_stop <= bal < low_warn
        for bal in (treg_bal, monid_bal)
    )
    return {
        "ok": True,
        "day": summary["day"],
        "spent_usd": round(spent_usd, 6),
        "total_usd": summary["total_usd"],
        "calls": int(summary.get("calls") or 0),
        "hits": int(summary.get("hits") or 0),
        "by_provider": summary.get("by_provider") or {},
        "summary": summary,
        "daily_cap_usd": round(daily_cap, 4),
        "remaining_usd": round(max(0.0, daily_cap - spent_usd), 6),
        "low_balance_warn_usd": round(low_warn, 4),
        "low_balance_stop_usd": round(low_stop, 4),
        "treg_balance_usd": treg_bal,
        "monid_balance_usd": monid_bal,
        "paid_allowed": len(stop_reasons) == 0,
        "low_balance_warning": low_balance_warning,
        "stop_reason": "; ".join(stop_reasons),
        "cached": cached,
    }


_BATCH_SCRAPE_MAX_TARGETS = 10
_BATCH_SCRAPE_MAX_JOBS = 20
_BATCH_TG_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_BATCH_TG_URL_PREFIX_RE = re.compile(
    r"^https?://(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?",
    re.IGNORECASE,
)
_BATCH_TG_BARE_DOMAIN_RE = re.compile(
    r"^(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?",
    re.IGNORECASE,
)
_BATCH_TG_RESERVED_HANDLES = frozenset(
    {"s", "joinchat", "share", "addstickers", "proxy", "iv", "login", "contact", "tg"}
)
_BATCH_MENTION_HANDLE_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z][A-Za-z0-9_]{3,31})\b")
_BATCH_TME_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})",
    re.IGNORECASE,
)
_BATCH_HTTP_URL_RE = re.compile(r"https?://[^\s<>\"')\]}]+", re.IGNORECASE)
_BATCH_SOCIAL_HOSTS = (
    "t.me",
    "telegram.me",
    "telegram.dog",
    "x.com",
    "twitter.com",
    "instagram.com",
    "tiktok.com",
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "linkedin.com",
)


def _normalize_single_batch_target(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("Каждая цель должна быть строкой")
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text):
        raise ValueError(f"Некорректная ссылка или handle Telegram: {raw!r}")
    if "://" in text:
        if not _BATCH_TG_URL_PREFIX_RE.match(text):
            raise ValueError(f"Разрешены только публичные ссылки t.me/... или @handle: {raw!r}")
        text = _BATCH_TG_URL_PREFIX_RE.sub("", text, count=1)
    elif _BATCH_TG_BARE_DOMAIN_RE.match(text):
        text = _BATCH_TG_BARE_DOMAIN_RE.sub("", text, count=1)
    elif "." in text.split("/", 1)[0]:
        raise ValueError(f"Неподдерживаемый домен в цели: {raw!r}")
    text = text.split("?", 1)[0].split("#", 1)[0].strip().lstrip("@").strip("/")
    if not text or text.startswith("+") or text.lower().startswith("joinchat"):
        raise ValueError(f"Приватные инвайт-ссылки не поддерживаются: {raw!r}")
    if "/" in text:
        head, tail = text.split("/", 1)
        if not tail.isdigit():
            raise ValueError(f"Ожидается публичный Telegram-канал/чат без подпутей: {raw!r}")
        text = head
    if text.lower() in _BATCH_TG_RESERVED_HANDLES or not _BATCH_TG_HANDLE_RE.fullmatch(text):
        raise ValueError(f"Некорректный публичный Telegram handle: {raw!r}")
    return text


def _normalize_batch_scrape_targets(raw_targets: Any) -> list[str]:
    if not isinstance(raw_targets, list):
        raise ValueError("Поле targets должно быть списком строк (1..10)")
    non_empty = [item for item in raw_targets if not (isinstance(item, str) and not item.strip())]
    if not non_empty:
        raise ValueError("Укажите хотя бы 1 публичный Telegram-канал или @handle")
    if len(non_empty) > _BATCH_SCRAPE_MAX_TARGETS:
        raise ValueError(f"Максимум {_BATCH_SCRAPE_MAX_TARGETS} целей за один запуск")
    out: list[str] = []
    seen_low: set[str] = set()
    for item in non_empty:
        handle = _normalize_single_batch_target(item)
        low = handle.lower()
        if low not in seen_low:
            seen_low.add(low)
            out.append(handle)
    return out


def _extract_batch_candidate_handles(texts: list[str], *, ignore_handle: str = "") -> list[str]:
    ignore_low = ignore_handle.strip().lstrip("@").lower()
    out: list[str] = []
    seen_low: set[str] = set()
    for text in texts:
        if not text:
            continue
        for pat in (_BATCH_MENTION_HANDLE_RE, _BATCH_TME_LINK_RE):
            for match in pat.finditer(text):
                cand = match.group(1).strip().lstrip("@")
                low = cand.lower()
                if (
                    not cand
                    or low == ignore_low
                    or low in _BATCH_TG_RESERVED_HANDLES
                    or low.endswith("bot")
                    or not _BATCH_TG_HANDLE_RE.fullmatch(cand)
                    or low in seen_low
                ):
                    continue
                seen_low.add(low)
                out.append(cand)
    return out


def _extract_batch_external_url(texts: list[str]) -> str:
    for text in texts:
        if not text:
            continue
        for match in _BATCH_HTTP_URL_RE.finditer(text):
            cand = match.group(0).rstrip(".,;:!?)\"'>]")
            host = (urllib.parse.urlparse(cand).hostname or "").lower().removeprefix("www.")
            if not host or "." not in host:
                continue
            if any(host == h or host.endswith("." + h) for h in _BATCH_SOCIAL_HOSTS):
                continue
            return cand
    return ""


def _call_fetch_posts_web_safe(fetch_fn, channel: str, limit: int) -> tuple[dict, list[str]]:
    try:
        sig = inspect.signature(fetch_fn)
        kw = {}
        if "limit" in sig.parameters:
            kw["limit"] = limit
        if "allow_paid" in sig.parameters:
            kw["allow_paid"] = False
    except (TypeError, ValueError):
        kw = {}
    res = fetch_fn(channel, **kw) if kw else fetch_fn(channel)
    if isinstance(res, tuple) and len(res) == 2:
        info = dict(res[0] or {}) if isinstance(res[0], dict) else {}
        posts = [str(p) for p in (res[1] or []) if str(p or "").strip()]
        return info, posts
    if isinstance(res, list):
        return {}, [str(p) for p in res if str(p or "").strip()]
    return {}, []


def _is_bot_lead_record(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    for key in ("username", "telegram_username", "tg_username"):
        raw_val = str(row.get(key) or "").strip().lstrip("@").lower()
        if raw_val and raw_val.endswith("bot"):
            return True
    return False


def _call_probe_handle_web_safe(probe_fn, handle: str) -> dict:
    res = probe_fn(handle)
    return dict(res) if isinstance(res, dict) else {}


def _build_batch_lead_record(
    *,
    username: str,
    title: str,
    bio: str,
    source_channel: str,
    channel_title: str,
    channel_about: str,
    snippet: str,
    external_url: str,
) -> dict:
    clean_user = str(username or "").strip().lstrip("@")
    display_name = str(title or "").strip() or clean_user
    company = str(channel_title or "").strip() or display_name
    angle = (bio or snippet or channel_about or "").strip()[:240]
    return {
        "name": display_name,
        "username": clean_user,
        "telegram_username": clean_user,
        "provider": "telegram",
        "company": company,
        "bio": bio,
        "url": external_url,
        "website": external_url,
        "their_angle": angle,
        "what_they_do": angle,
        "category": "SaaS / AI",
        "lead_source": "batch_scrape",
        "source": "batch_scrape",
        "source_channel": source_channel,
        "segment": "whale",
        "language": "en",
        "icp_score": 75,
    }


def _collect_web_batch_leads_sync(targets: list[str], limit: int) -> list[dict]:
    from leadgen import tg_web_client as twc

    leads: list[dict] = []
    seen_users: set[str] = set()
    for ch in targets:
        if len(leads) >= limit:
            break
        info, posts = _call_fetch_posts_web_safe(twc.fetch_channel_posts_web, ch, limit)
        ch_title = str(info.get("title") or "").strip()
        ch_about = str(info.get("about") or info.get("bio") or "").strip()
        channel_ext_url = _extract_batch_external_url([ch_about, *posts])
        candidates = _extract_batch_candidate_handles([ch_about, *posts], ignore_handle=ch)
        if not candidates and not posts and not ch_about:
            candidates = [ch]
        for cand in candidates:
            if len(leads) >= limit:
                break
            if cand.lower().endswith("bot") or cand.lower() in seen_users:
                continue
            probe = _call_probe_handle_web_safe(twc.probe_tme_handle_web, cand)
            if str(probe.get("kind") or "").strip().lower() != "user":
                continue
            resolved_user = str(probe.get("handle") or cand).strip().lstrip("@")
            if not resolved_user or resolved_user.lower().endswith("bot"):
                continue
            if resolved_user.lower() in seen_users:
                continue
            seen_users.add(resolved_user.lower())
            matching_post = next(
                (p for p in posts if re.search(rf"(?:@|t\.me/){re.escape(cand)}\b", p, re.IGNORECASE)),
                "",
            )
            post_ext_url = _extract_batch_external_url([str(probe.get("bio") or ""), matching_post])
            leads.append(
                _build_batch_lead_record(
                    username=resolved_user,
                    title=str(probe.get("title") or "").strip(),
                    bio=str(probe.get("bio") or "").strip(),
                    source_channel=ch,
                    channel_title=ch_title,
                    channel_about=ch_about,
                    snippet=matching_post,
                    external_url=post_ext_url or channel_ext_url,
                )
            )
    return leads[:limit]


async def _collect_hybrid_batch_leads(
    conn: sqlite3.Connection,
    targets: list[str],
    limit: int,
) -> tuple[list[dict], str, str]:
    from leadgen.vps_autonomous_replenish import find_ro_scraper_sessions

    with locked_conn(conn):
        ro_sessions = find_ro_scraper_sessions(conn, allow_phone_checker_ro_fallback=True)
    if not ro_sessions:
        raise RuntimeError(
            "Режим hybrid недоступен: не найдена изолированная RO-сессия "
            "(signals_ro* или phone_checker_2+). Использование боевых аккаунтов запрещено."
        )
    ro_sess = ro_sessions[0]
    leads = await asyncio.to_thread(_collect_web_batch_leads_sync, targets, limit)
    seen_users = {str(r.get("username") or "").strip().lower() for r in leads if r.get("username")}
    mode_used = "web_only_fallback"

    api_id_raw, api_hash = _resolve_tg_creds(conn)
    if api_id_raw.isdigit() and int(api_id_raw) > 0 and api_hash and len(leads) < limit:
        from telethon import TelegramClient
        from leadgen.tg_scrape_posters import (
            load_json_state,
            save_json_state,
            scrape_group,
        )

        runtime_state_dir = Path(
            os.environ.get("LEADGEN_STATE_DIR") or (ROOT / "data" / "leadgen_state")
        )
        entity_cache_path = str(runtime_state_dir / "entity_cache.json")
        profile_cache_path = str(runtime_state_dir / "profile_cache.json")
        cursor_path = str(runtime_state_dir / "group_cursors.json")

        from app.telegram_gateway import deterministic_device_profile

        ro_profile_seed = (zlib.crc32(str(ro_sess.name).encode("utf-8")) & 0xFFFFFFFF) or 1
        ro_device_profile = deterministic_device_profile(ro_profile_seed)
        client = TelegramClient(
            str(ro_sess),
            int(api_id_raw),
            api_hash,
            device_model=ro_device_profile["device_model"],
            system_version=ro_device_profile["system_version"],
            app_version=ro_device_profile["app_version"],
            lang_code=ro_device_profile["lang_code"],
            system_lang_code=ro_device_profile["system_lang_code"],
        )
        entity_cache = load_json_state(entity_cache_path)
        profile_cache = load_json_state(profile_cache_path)
        cursors = load_json_state(cursor_path)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError(
                    f"Изолированная RO-сессия {ro_sess.name} не авторизована; MTProto hybrid пропущен."
                )
            mode_used = "hybrid_mtproto"
            with open(os.devnull, "w", encoding="utf-8") as null_fh:
                for ch in targets:
                    if len(leads) >= limit:
                        break
                    rows = await scrape_group(
                        client,
                        ch,
                        min(limit * 4, 400),
                        1.0,
                        null_fh,
                        [],
                        mode="hybrid",
                        member_limit=min(limit, 150),
                        send=False,
                        entity_cache=entity_cache,
                        profile_cache=profile_cache,
                        cursors=cursors,
                        allow_rule5_bypass=False,
                    )
                    for row in rows:
                        if len(leads) >= limit:
                            break
                        if _is_bot_lead_record(row):
                            continue
                        uname = str(row.get("username") or "").strip().lstrip("@")
                        if not uname or uname.lower().endswith("bot") or uname.lower() in seen_users:
                            continue
                        seen_users.add(uname.lower())
                        ext_u = _extract_batch_external_url([str(row.get("bio") or ""), str(row.get("sample") or "")])
                        leads.append(
                            _build_batch_lead_record(
                                username=uname,
                                title=str(row.get("name") or "").strip(),
                                bio=str(row.get("bio") or "").strip(),
                                source_channel=ch,
                                channel_title=ch,
                                channel_about="",
                                snippet=str(row.get("sample") or ""),
                                external_url=ext_u,
                            )
                        )
        finally:
            save_json_state(entity_cache_path, entity_cache)
            save_json_state(profile_cache_path, profile_cache)
            save_json_state(cursor_path, cursors)
            await client.disconnect()

    return leads[:limit], ro_sess.name, mode_used


def _auto_ingest_batch_leads_with_rule5(
    conn: sqlite3.Connection,
    leads: list[dict],
) -> tuple[int, dict, dict]:
    from app.leadgen_settings import get_leadgen_config
    from leadgen.vps_autonomous_replenish import ingest_v2_routed_leads

    if not leads:
        return 0, {}, {"forbidden_pattern_count": 0, "rolled_back_count": 0, "campaigns": [], "ok": True}

    rolled_back_count = 0
    with locked_conn(conn):
        pre_existing_ids = {
            int(r[0]) for r in conn.execute("SELECT id FROM campaign_recipients").fetchall()
        }
        cfg = get_leadgen_config(conn)
        ingest_stats = ingest_v2_routed_leads(conn, leads, cfg=cfg, auto_push=True)
        rule5_campaigns: list[dict] = []
        forbidden_total = 0
        for camp_obj in (ingest_stats.get("campaigns") or {}).values():
            if not isinstance(camp_obj, dict) or not camp_obj.get("id"):
                continue
            prev = preview_outreach_batch(conn, int(camp_obj["id"]), sample_size=5, strict=False)
            forb = int(prev.get("forbidden_pattern_count") or 0)
            forbidden_total += forb
            rule5_campaigns.append(
                {
                    "campaign_id": int(camp_obj["id"]),
                    "campaign_name": camp_obj.get("name"),
                    "sample_count": int(prev.get("sample_count") or 0),
                    "forbidden_pattern_count": forb,
                    "ok": bool(prev.get("ok", True)) and forb == 0,
                }
            )
        if forbidden_total > 0:
            after_ids = {
                int(r[0]) for r in conn.execute("SELECT id FROM campaign_recipients").fetchall()
            }
            new_ids = sorted(after_ids - pre_existing_ids)
            if new_ids:
                for start in range(0, len(new_ids), 200):
                    chunk = new_ids[start : start + 200]
                    placeholders = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"DELETE FROM campaign_recipients WHERE id IN ({placeholders})",
                        tuple(chunk),
                    )
                conn.commit()
                rolled_back_count = len(new_ids)
    ingested_count = (
        0
        if forbidden_total > 0
        else (
            int(ingest_stats.get("whales_ingested") or 0)
            + int(ingest_stats.get("ru_experts_ingested") or 0)
            + int(ingest_stats.get("vacancy_ingested") or 0)
            + int(ingest_stats.get("social_manual_ingested") or 0)
            + int(ingest_stats.get("vacancy_assisted_ingested") or 0)
        )
    )
    rule5_summary = {
        "forbidden_pattern_count": forbidden_total,
        "rolled_back_count": rolled_back_count,
        "campaigns": rule5_campaigns,
        "ok": forbidden_total == 0,
    }
    return ingested_count, ingest_stats, rule5_summary


async def _invoke_batch_scrape_runner(runner, app_obj: FastAPI, job: dict):
    try:
        sig = inspect.signature(runner)
        params = list(sig.parameters.values())
        param_names = {p.name for p in params}
        has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    except (TypeError, ValueError):
        params = []
        param_names = set()
        has_kw = False

    if "job" in param_names or (len(params) in (1, 2) and not {"targets", "mode"} & param_names):
        if len(params) >= 2 and ("app" in param_names or params[1].name in ("app", "app_obj")):
            res = runner(job, app_obj)
        else:
            res = runner(job)
    else:
        kw: dict = {}
        available = {
            "job": job,
            "job_id": job["job_id"],
            "targets": list(job["targets"]),
            "mode": job["mode"],
            "limit": job["limit"],
            "auto_ingest": job["auto_ingest"],
            "conn": app_obj.state.conn,
            "app": app_obj,
        }
        for k, v in available.items():
            if has_kw or k in param_names:
                kw[k] = v
        res = runner(**kw)
    if inspect.isawaitable(res):
        res = await res
    return res


async def _execute_batch_scrape_job(app_obj: FastAPI, job: dict) -> None:
    job["status"] = "running"
    job["started_at"] = utc_now()
    try:
        custom_runner = getattr(app_obj.state, "_batch_scrape_runner", None)
        if custom_runner is not None:
            res = await _invoke_batch_scrape_runner(custom_runner, app_obj, job)
            if isinstance(res, list):
                job["leads"] = [dict(r) for r in res if isinstance(r, dict) and not _is_bot_lead_record(r)]
                job["leads_found"] = len(job["leads"])
            elif isinstance(res, dict):
                has_leads_list = "leads" in res and isinstance(res["leads"], list)
                if has_leads_list:
                    job["leads"] = [
                        dict(r)
                        for r in res["leads"]
                        if isinstance(r, dict) and not _is_bot_lead_record(r)
                    ]
                    job["leads_found"] = len(job["leads"])
                for key in ("leads_found", "ingested_count", "ingest_stats", "rule5_preview", "ro_session", "mode_used", "error"):
                    if key == "leads_found" and has_leads_list:
                        continue
                    if key in res and res[key] is not None:
                        job[key] = res[key]
            if job.get("auto_ingest") and job.get("leads") and job.get("rule5_preview") is None:
                ing_cnt, ing_stats, r5 = await asyncio.to_thread(
                    _auto_ingest_batch_leads_with_rule5,
                    app_obj.state.conn,
                    list(job["leads"]),
                )
                job["ingested_count"] = ing_cnt
                job["ingest_stats"] = ing_stats
                job["rule5_preview"] = r5
            r5_prev = job.get("rule5_preview")
            if isinstance(r5_prev, dict) and int(r5_prev.get("forbidden_pattern_count") or 0) > 0:
                job["status"] = "failed"
                job["error"] = job.get("error") or "Rule 5 violation: forbidden_pattern_count > 0"
            elif job.get("error"):
                job["status"] = "failed"
            else:
                job["status"] = "completed"
            return

        if job["mode"] == "hybrid":
            leads, ro_name, mode_used = await _collect_hybrid_batch_leads(
                app_obj.state.conn,
                list(job["targets"]),
                int(job["limit"]),
            )
            job["ro_session"] = ro_name
            job["mode_used"] = mode_used
        else:
            leads = await asyncio.to_thread(
                _collect_web_batch_leads_sync,
                list(job["targets"]),
                int(job["limit"]),
            )
            job["mode_used"] = "web"

        clean_leads = [
            r
            for r in leads
            if not _is_bot_lead_record(r)
        ]
        job["leads"] = clean_leads
        job["leads_found"] = len(clean_leads)
        if job["auto_ingest"]:
            ing_cnt, ing_stats, r5 = await asyncio.to_thread(
                _auto_ingest_batch_leads_with_rule5,
                app_obj.state.conn,
                clean_leads,
            )
            job["ingested_count"] = ing_cnt
            job["ingest_stats"] = ing_stats
            job["rule5_preview"] = r5
            if int(r5.get("forbidden_pattern_count") or 0) > 0:
                job["status"] = "failed"
                job["error"] = "Rule 5 violation: forbidden_pattern_count > 0"
                return
        job["status"] = "completed"
    except Exception as exc:
        _runtime_logger.warning("Batch scrape job %s failed: %s", job.get("job_id"), exc)
        job["status"] = "failed"
        job["error"] = str(exc) or "Ошибка batch-сбора"
    finally:
        job["finished_at"] = utc_now()


def _resolve_tg_creds(conn=None) -> tuple[str, str]:
    api_id = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    if not api_id or not api_hash:
        if conn is not None:
            try:
                rows = dict(
                    conn.execute(
                        "SELECT key, value FROM kv_settings WHERE key IN ('tg_api_id', 'tg_api_hash')"
                    ).fetchall()
                )
                api_id = api_id or str(rows.get("tg_api_id") or "").strip()
                api_hash = api_hash or str(rows.get("tg_api_hash") or "").strip()
            except Exception:
                pass
        if (not api_id or not api_hash) and not should_skip_dotenv():
            api_id = "2040"
            api_hash = "b18441a1ff607e10a989891a5462e627"
    return api_id, api_hash


def should_enable_live_tg_runtime(conn=None, gateway=None) -> bool:
    if os.getenv("DISABLE_TG_WATCHES") == "1":
        return False
    if gateway is not None:
        return True
    if is_ephemeral_runtime():
        return False
    if is_vps_runtime():
        return True
    # Render containers must never auto-connect MTProto sessions (VPS is the sole canonical runtime).
    if os.getenv("RENDER", "").strip().lower() in ("1", "true", "yes"):
        return False
    if os.getenv("ALLOW_LOCAL_TG_SESSIONS", "").strip().lower() in ("1", "true", "yes"):
        return True
    from app.cloud_persistence import _resolve_r2_config

    if _resolve_r2_config(conn) is not None:
        return False
    return True


def _seed_gateway_session_strings(conn, gateway) -> None:
    if conn is None or gateway is None or not hasattr(gateway, "set_session_string"):
        return
    try:
        rows = conn.execute(
            "SELECT session_path, session_string FROM accounts WHERE session_path IS NOT NULL AND session_string IS NOT NULL"
        ).fetchall()
        for s_path, s_str in rows:
            if s_path and s_str:
                gateway.set_session_string(str(s_path), str(s_str))
    except Exception:
        pass


def _resolve_app_gateway(app, provider: str = "telegram"):
    norm = str(provider or "telegram").strip().lower()
    if norm == "whatsapp":
        wa_gw = getattr(app.state, "wa_gateway", None)
        if wa_gw is not None:
            return wa_gw
        if os.getenv("WAHA_BASE_URL", "").strip():
            from app.whatsapp_gateway import WahaWhatsAppGateway

            wa_gw = WahaWhatsAppGateway()
            conn = getattr(app.state, "conn", None)
            if conn is not None:
                try:
                    with locked_conn(conn):
                        wa_proxy_rows = conn.execute(
                            """
                            SELECT session_path, proxy_url FROM accounts
                            WHERE COALESCE(provider, 'telegram') = 'whatsapp'
                              AND proxy_url IS NOT NULL
                              AND TRIM(proxy_url) != ''
                            """
                        ).fetchall()
                    for r in wa_proxy_rows:
                        sp = str(r["session_path"] or "").strip()
                        pu = str(r["proxy_url"] or "").strip()
                        if sp and pu:
                            try:
                                wa_gw.set_proxy(sp, pu)
                            except (GatewayError, ValueError):
                                pass
                except Exception:
                    pass
            app.state.wa_gateway = wa_gw
            return wa_gw
        return None
    if not getattr(app.state, "tg_lease_ready", True):
        return None
    if app.state.gateway is not None:
        return app.state.gateway
    conn = getattr(app.state, "conn", None)
    with locked_conn(conn):
        if not should_enable_live_tg_runtime(conn, None):
            return None
        api_id, api_hash = _resolve_tg_creds(conn)
        if not api_id or not api_hash:
            return None
        gateway = TelethonGateway()
        _seed_gateway_session_strings(conn, gateway)
    app.state.gateway = gateway
    return gateway


def _gateway(request: Request):
    if not getattr(request.app.state, "tg_lease_ready", True):
        raise HTTPException(
            status_code=503,
            detail="Переключение релиза Telegram-сессий, повторите через 5 сек",
        )
    gateway = request.app.state.gateway
    if gateway is not None:
        return gateway
    conn = getattr(request.app.state, "conn", None)
    with locked_conn(conn):
        enable_live = should_enable_live_tg_runtime(conn, None)
    if not enable_live and not is_ephemeral_runtime():
        raise HTTPException(
            status_code=409,
            detail="Локальное подключение Telegram отключено для защиты прод-сессий на VPS от AUTH_KEY_DUPLICATED. Задайте ALLOW_LOCAL_TG_SESSIONS=1 для явного локального входа.",
        )
    with locked_conn(conn):
        api_id, api_hash = _resolve_tg_creds(conn)
        if not api_id or not api_hash:
            raise HTTPException(status_code=400, detail=KEYS_DETAIL)
        gateway = TelethonGateway()
        _seed_gateway_session_strings(conn, gateway)
    request.app.state.gateway = gateway
    return gateway


def _gateway_for_provider(request: Request, provider: str = "telegram"):
    norm = str(provider or "telegram").strip().lower()
    if norm == "whatsapp":
        return _resolve_app_gateway(request.app, "whatsapp")
    return _gateway(request)


def _gateway_for_account(request: Request, account_id: int):
    try:
        with locked_conn(request.app.state.conn):
            account = load_account(request.app.state.conn, account_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Не найдено") from exc
    return _gateway_for_provider(request, account.get("provider") or "telegram")


def _extract_conn(args, kwargs):
    for val in args:
        if isinstance(val, sqlite3.Connection):
            return val
    for val in kwargs.values():
        if isinstance(val, sqlite3.Connection):
            return val
    return None


def _call(func, *args, **kwargs):
    conn = _extract_conn(args, kwargs)
    try:
        if conn is not None:
            with locked_conn(conn):
                return func(*args, **kwargs)
        return func(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Не найдено") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _resolve_db_file_path_fast(conn_obj) -> str | None:
    if conn_obj is None:
        return None
    cached = getattr(conn_obj, "_db_file_path", None)
    if cached:
        return str(cached)
    try:
        with locked_conn(conn_obj):
            rows = conn_obj.execute("PRAGMA database_list").fetchall()
        for r in rows:
            name = r[1] if not isinstance(r, dict) else r.get("name")
            file_p = r[2] if not isinstance(r, dict) else r.get("file")
            if name == "main" and file_p and str(file_p) != ":memory:":
                try:
                    setattr(conn_obj, "_db_file_path", str(file_p))
                except Exception:
                    pass
                return str(file_p)
    except Exception:
        return None
    return None


def _run_on_ro_db(db_file: str, func, *args, **kwargs):
    ro_conn = get_thread_readonly_conn(db_file)
    try:
        return func(ro_conn, *args, **kwargs)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Не найдено") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _conn_has_uncommitted_tx(conn_obj) -> bool:
    """Lock-free check whether ThreadSafeConnection has uncommitted writes/tx."""
    if conn_obj is None:
        return False
    if isinstance(conn_obj, ThreadSafeConnection):
        return bool(
            getattr(conn_obj, "_has_uncommitted_write", False)
            or int(getattr(conn_obj, "_explicit_tx_depth", 0) or 0) > 0
        )
    return bool(getattr(conn_obj, "in_transaction", False))


async def _call_ro_async(conn_obj, func, *args, **kwargs):
    db_file = _resolve_db_file_path_fast(conn_obj)
    if (
        db_file
        and os.path.isfile(db_file)
        and not _conn_has_uncommitted_tx(conn_obj)
    ):
        try:
            return await asyncio.to_thread(_run_on_ro_db, db_file, func, *args, **kwargs)
        except sqlite3.OperationalError as exc:
            if "readonly" not in str(exc).lower():
                raise HTTPException(status_code=500, detail=str(exc)) from exc
    return _call(func, conn_obj, *args, **kwargs)


def _db_mtime_sig(db_file: str | None) -> tuple[int, int, int, int] | None:
    if not db_file:
        return None
    try:
        st_db = os.stat(db_file)
        try:
            st_wal = os.stat(f"{db_file}-wal")
            wal_sig = (st_wal.st_mtime_ns, st_wal.st_size)
        except OSError:
            wal_sig = (0, 0)
        return (st_db.st_mtime_ns, st_db.st_size, wal_sig[0], wal_sig[1])
    except OSError:
        return None


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode(
        "utf-8"
    )


def _dialogs_has_read_outbox_col(ro_conn: sqlite3.Connection) -> bool:
    if "read_outbox_max_id" in get_table_columns(ro_conn, "dialogs"):
        return True
    cache = getattr(ro_conn, "_table_cols_cache", None)
    if isinstance(cache, dict):
        cache.pop("dialogs", None)
    return "read_outbox_max_id" in get_table_columns(ro_conn, "dialogs")


def _leads_logical_watermark(ro_conn: sqlite3.Connection) -> tuple:
    read_outbox_sql = (
        "(SELECT COALESCE(SUM(COALESCE(read_outbox_max_id, 0)), 0) FROM dialogs)"
        if _dialogs_has_read_outbox_col(ro_conn)
        else "0"
    )
    row = ro_conn.execute(
        f"""
        SELECT
            (SELECT COUNT(*) FROM leads),
            (SELECT COALESCE(MAX(id), 0) FROM leads),
            (SELECT COALESCE(MAX(updated_at), '') FROM leads),
            (SELECT COUNT(*) FROM dialogs),
            (SELECT COALESCE(MAX(id), 0) FROM dialogs),
            (SELECT COALESCE(SUM(unread_count), 0) FROM dialogs),
            (SELECT COALESCE(MAX(last_message_at), '') FROM dialogs),
            (SELECT COUNT(*) FROM dialogs WHERE lead_id IS NOT NULL),
            (SELECT COUNT(*) FROM dialogs WHERE COALESCE(archived, 0) = 0),
            (SELECT COALESCE(SUM(COALESCE(last_from_peer, 0)), 0) FROM dialogs),
            {read_outbox_sql},
            (SELECT COUNT(*) FROM campaign_recipients),
            (SELECT COALESCE(MAX(updated_at), '') FROM campaign_recipients),
            (SELECT COUNT(*) FROM messages),
            (SELECT COALESCE(MAX(id), 0) FROM messages),
            (SELECT COUNT(*) FROM accounts),
            (SELECT COUNT(*) FROM campaigns),
            (SELECT COALESCE(MAX(updated_at), '') FROM campaigns),
            (SELECT COUNT(*) FROM campaign_steps)
        """
    ).fetchone()
    return tuple(row) if row is not None else ()


_COMPACT_LEAD_STRIP_KEYS = (
    "extra_json",
    "raw_json",
    "dossier_json",
    "manual_draft_text",
    "offer_details",
    "secondary_contact_json",
    "description",
    "manual_action_url",
    "url",
    "airtable_record_id",
    "airtable_synced_at",
    "company_domain",
    "offer_type",
    "next_delay_hours",
)

_COMPACT_LEAD_KEEP_NONE_KEYS = frozenset(
    (
        "id",
        "account_id",
        "dialog_id",
        "status",
        "name",
        "username",
        "phone",
        "company",
        "amount",
        "monthly_value",
        "currency",
        "video_status",
        "read_status",
        "last_message_at",
        "last_message_preview",
        "last_from_peer",
        "last_message_is_read",
        "lead_source",
        "segment",
        "folder_id",
        "provider",
        "is_waiting_our_answer",
        "created_at",
        "updated_at",
    )
)


def _finalize_lead_rows(
    rows: list,
    segment: str,
    compact: int = 0,
) -> list[dict]:
    seg_filter = _parse_segment_filter(segment)
    is_compact = int(compact or 0) == 1
    normalized: list[dict] = []
    for ld in rows:
        if not isinstance(ld, dict):
            continue
        _normalize_lead_v2_fields(ld)
        ld["is_waiting_our_answer"] = is_waiting_our_answer(
            ld.get("last_from_peer"),
            ld.get("status"),
            ld.get("airtable_status"),
        )
        if seg_filter and ld["segment"] not in seg_filter:
            continue
        if is_compact:
            for strip_k in _COMPACT_LEAD_STRIP_KEYS:
                ld.pop(strip_k, None)
            note_val = ld.get("note")
            if isinstance(note_val, str) and len(note_val) > 240:
                ld["note"] = note_val[:240]
            for trunc_k, max_len in (
                ("next_step", 140),
                ("who_is", 160),
                ("who_is_summary", 160),
                ("last_message_preview", 160),
            ):
                t_val = ld.get(trunc_k)
                if isinstance(t_val, str) and len(t_val) > max_len:
                    ld[trunc_k] = t_val[:max_len]
            for k_item in list(ld.keys()):
                if ld[k_item] is None and k_item not in _COMPACT_LEAD_KEEP_NONE_KEYS:
                    del ld[k_item]
        normalized.append(ld)
    return normalized


def _summarize_lead_items(items: list[dict], *, per_stage: int, truncated: bool = False) -> dict:
    stage_counts: dict[str, int] = {}
    stage_sums: dict[str, int] = {}
    waiting_videos_total = 0
    videos_silent_24h_total = 0
    calls_total = 0
    whales_total = 0
    for ld in items:
        raw_st = str(ld.get("status") or "new").strip().lower() or "new"
        st_key = "unqualified" if raw_st in UNQUALIFIED_STATUS_ALIASES else raw_st
        raw_amt = ld.get("amount") if ld.get("amount") is not None else ld.get("monthly_value")
        try:
            num_amt = float(raw_amt or 0)
        except (TypeError, ValueError):
            num_amt = 0.0
        amt_val = int(round(num_amt)) if num_amt > 0 else 0
        stage_counts[st_key] = stage_counts.get(st_key, 0) + 1
        stage_sums[st_key] = stage_sums.get(st_key, 0) + amt_val
        if not is_closed_lead_status(st_key, ld.get("airtable_status")):
            vs = ld.get("video_status")
            if vs == "waiting_videos":
                waiting_videos_total += 1
            elif vs == "videos_silent_24h":
                videos_silent_24h_total += 1
            if (
                st_key == "call_scheduled"
                or bool(str(ld.get("call_at") or "").strip())
                or "call" in str(ld.get("airtable_status") or "").lower()
            ):
                calls_total += 1
            if str(ld.get("segment") or "").strip().lower() == "whale" or amt_val >= 5000:
                whales_total += 1
    total_leads = len(items)
    won_value = stage_sums.get("won", 0)
    lost_value = stage_sums.get("lost", 0)
    unqualified_value = stage_sums.get("unqualified", 0)
    won_leads_count = stage_counts.get("won", 0)
    lost_leads_count = stage_counts.get("lost", 0)
    unqualified_leads_count = stage_counts.get("unqualified", 0)
    pipeline_value = sum(
        v for k, v in stage_sums.items() if k not in ("won", "lost", "unqualified")
    )
    return {
        "items": items,
        "total": total_leads,
        "truncated": truncated,
        "per_stage": per_stage,
        "stage_counts": stage_counts,
        "stage_sums": stage_sums,
        "totals": {
            "total_leads": total_leads,
            "pipeline_value": pipeline_value,
            "won_value": won_value,
            "lost_value": lost_value,
            "unqualified_value": unqualified_value,
            "total_pool_money": pipeline_value + won_value,
            "active_leads_count": total_leads - won_leads_count - lost_leads_count - unqualified_leads_count,
            "won_leads_count": won_leads_count,
            "unqualified_leads_count": unqualified_leads_count,
        },
        "chip_counts": {
            "all": total_leads,
            "waiting_videos": waiting_videos_total,
            "videos_silent_24h": videos_silent_24h_total,
            "calls": calls_total,
            "whales": whales_total,
        },
    }


def _search_leads_enriched(
    conn: sqlite3.Connection,
    q: str,
    status: str | None,
    folder_id: int | None,
    provider: str | None,
    segment: str,
    compact: int = 0,
):
    rows = search_leads(conn, q, status, folder_id, provider=provider)
    if isinstance(rows, list):
        return _finalize_lead_rows(rows, segment, compact=compact)
    return rows


def _search_leads_payload(
    conn: sqlite3.Connection,
    q: str,
    status: str | None,
    folder_id: int | None,
    provider: str | None,
    segment: str,
    compact: int = 0,
    per_stage: int = 0,
):
    eff_per_stage = max(0, min(int(per_stage or 0), 500))
    if eff_per_stage <= 0:
        return _search_leads_enriched(
            conn, q, status, folder_id, provider=provider, segment=segment, compact=compact
        )
    clean_q = (q or "").strip()
    clean_seg = (segment or "").strip()
    if clean_q or clean_seg:
        items = _search_leads_enriched(
            conn, q, status, folder_id, provider=provider, segment=segment, compact=compact
        )
        return _summarize_lead_items(
            items if isinstance(items, list) else [],
            per_stage=eff_per_stage,
            truncated=False,
        )
    bundle = search_leads_windowed(
        conn,
        status=status,
        folder_id=folder_id,
        provider=provider,
        per_stage=eff_per_stage,
    )
    bundle["items"] = _finalize_lead_rows(
        bundle.get("items") or [], "", compact=compact
    )
    return bundle


def _search_leads_enriched_json_bytes(
    conn: sqlite3.Connection,
    q: str,
    status: str | None,
    folder_id: int | None,
    provider: str | None,
    segment: str,
    compact: int = 0,
    per_stage: int = 0,
) -> bytes:
    return _json_bytes(
        _search_leads_payload(
            conn,
            q,
            status,
            folder_id,
            provider=provider,
            segment=segment,
            compact=compact,
            per_stage=per_stage,
        )
    )


def _search_leads_enriched_json_bytes_with_watermark(
    conn: sqlite3.Connection,
    q: str,
    status: str | None,
    folder_id: int | None,
    provider: str | None,
    segment: str,
    compact: int = 0,
    per_stage: int = 0,
) -> tuple[tuple | None, bytes]:
    wm_before = _leads_logical_watermark(conn)
    raw = _search_leads_enriched_json_bytes(
        conn,
        q,
        status,
        folder_id,
        provider=provider,
        segment=segment,
        compact=compact,
        per_stage=per_stage,
    )
    wm_after = _leads_logical_watermark(conn)
    return (wm_before if wm_before == wm_after else None, raw)


def _fetch_inbox_and_enrich(
    conn: sqlite3.Connection,
    *,
    unified: bool,
    account_id: int | None,
    q: str,
    chip: str | None,
    provider: str | None,
    status: str | None,
    with_counts: bool,
    crm_only: bool,
    fetch_limit: int | None,
    seg_filter: set[str],
    out_limit: int | None = None,
    queue: str | None = None,
    folder_id: int | None = None,
    compact: int = 0,
):
    if unified:
        res = list_unified_inbox(
            conn,
            account_id,
            q,
            chip,
            provider,
            status,
            with_counts,
            crm_only=bool(crm_only),
            limit=fetch_limit,
        )
    else:
        res = list_inbox(
            conn,
            account_id,
            q,
            chip,
            provider,
            status,
            with_counts,
            crm_only=bool(crm_only),
            limit=fetch_limit,
        )
    return _enrich_and_filter_inbox_result(
        conn,
        res,
        seg_filter,
        limit=out_limit,
        queue=queue,
        folder_id=folder_id,
        compact=compact,
    )


def _fetch_inbox_and_enrich_json_bytes(
    conn: sqlite3.Connection,
    *,
    unified: bool,
    account_id: int | None,
    q: str,
    chip: str | None,
    provider: str | None,
    status: str | None,
    with_counts: bool,
    crm_only: bool,
    fetch_limit: int | None,
    seg_filter: set[str],
    out_limit: int | None = None,
    queue: str | None = None,
    folder_id: int | None = None,
    compact: int = 0,
) -> bytes:
    return _json_bytes(
        _fetch_inbox_and_enrich(
            conn,
            unified=unified,
            account_id=account_id,
            q=q,
            chip=chip,
            provider=provider,
            status=status,
            with_counts=with_counts,
            crm_only=crm_only,
            fetch_limit=fetch_limit,
            seg_filter=seg_filter,
            out_limit=out_limit,
            queue=queue,
            folder_id=folder_id,
            compact=compact,
        )
    )


def _fetch_campaign_detail_json_bytes(conn: sqlite3.Connection, campaign_id: int) -> bytes:
    camp = get_campaign(conn, campaign_id)
    if isinstance(camp, dict):
        camp["custom_step_templates"] = _parse_campaign_templates_json(
            camp.get("custom_step_templates_json")
        )
    return _json_bytes(camp)


def _get_analytics_summary_json_bytes(conn: sqlite3.Connection, *, period: str) -> bytes:
    return _json_bytes(get_analytics_summary(conn, period=period))


def _get_leadgen_daily_json_bytes(conn: sqlite3.Connection, *, period: str) -> bytes:
    return _json_bytes(get_leadgen_daily_analytics(conn, period=period))


def _get_today_focus_json_bytes(
    conn: sqlite3.Connection,
    *,
    now: str | None = None,
    stale_days: int = 3,
) -> bytes:
    from app.events import get_today_focus

    return _json_bytes(get_today_focus(conn, now=now, stale_days=stale_days))


def _try_read_cached_avatar_ro(
    ro_conn: sqlite3.Connection,
    dialog_id: int,
) -> tuple[bytes, str, str] | None:
    row = ro_conn.execute(
        """
        SELECT d.title, d.username, d.provider,
               a.provider AS account_provider,
               l.name AS lead_name, l.company AS lead_company
        FROM dialogs d
        LEFT JOIN accounts a ON a.id = d.account_id
        LEFT JOIN leads l ON l.id = d.lead_id
        WHERE d.id = ?
        LIMIT 1
        """,
        (int(dialog_id),),
    ).fetchone()
    if row is None:
        raise LookupError("dialog")

    avatars_dir = _inbox_mod.INBOX_MEDIA_DIR / "avatars"
    cached_jpg = avatars_dir / f"dialog_{int(dialog_id)}.jpg"
    try:
        if cached_jpg.is_file() and cached_jpg.stat().st_size > 64:
            cached_bytes = cached_jpg.read_bytes()
            if len(cached_bytes) > 64:
                return (
                    cached_bytes,
                    _inbox_mod._sniff_avatar_mime(cached_bytes) or "image/jpeg",
                    "private, max-age=3600",
                )
    except OSError:
        pass

    miss_marker = avatars_dir / f"dialog_{int(dialog_id)}.none"
    if _inbox_mod._is_fresh_miss_marker(miss_marker):
        data = as_dict(row)
        provider = (
            str(data.get("provider") or data.get("account_provider") or "telegram")
            .strip()
            .lower()
        )
        svg_bytes = _inbox_mod._build_dialog_avatar_svg(
            dialog_id=int(dialog_id),
            title=str(data.get("title") or data.get("lead_name") or ""),
            username=str(data.get("username") or ""),
            company=str(data.get("lead_company") or ""),
            provider=provider,
        )
        return (svg_bytes, "image/svg+xml", "private, max-age=300")
    return None


def _fetch_inbox_counts_bundle(
    conn: sqlite3.Connection,
    account_id: int | None,
    q: str,
    provider: str | None,
    status: str | None,
    crm_only: bool,
) -> dict:
    counts = get_inbox_counts(
        conn,
        account_id,
        q,
        provider,
        status,
        crm_only=bool(crm_only),
    )
    workspace_total = get_workspace_total_dialogs(conn, crm_only=bool(crm_only))
    return {
        "counts": counts,
        "workspace_total_dialogs": workspace_total,
        "total_dialogs": workspace_total,
        **counts,
    }


def _fetch_inbox_counts_bundle_json_bytes_with_watermark(
    conn: sqlite3.Connection,
    account_id: int | None,
    q: str,
    provider: str | None,
    status: str | None,
    crm_only: bool,
) -> tuple[tuple | None, bytes]:
    wm_before = _leads_logical_watermark(conn)
    raw = _json_bytes(
        _fetch_inbox_counts_bundle(
            conn, account_id, q, provider, status, bool(crm_only)
        )
    )
    wm_after = _leads_logical_watermark(conn)
    return (wm_before if wm_before == wm_after else None, raw)


def _fetch_campaigns_payload(conn: sqlite3.Connection, *, include_recipients: bool = True) -> list:
    camps = list_campaigns(conn, include_recipients=include_recipients)
    if isinstance(camps, list):
        for c in camps:
            if isinstance(c, dict):
                c["custom_step_templates"] = _parse_campaign_templates_json(
                    c.get("custom_step_templates_json")
                )
    return camps


def _check_account_exists_ro(conn: sqlite3.Connection, account_id: int) -> None:
    row = conn.execute("SELECT id FROM accounts WHERE id = ?", (int(account_id),)).fetchone()
    if row is None:
        raise LookupError("account")


async def _call_async(func, *args, **kwargs):
    try:
        return await func(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Не найдено") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except GatewayError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class InboxHub:
    def __init__(self):
        self._lock = threading.Lock()
        self._subs = {}
        self._loops = {}
        self._closed = False

    @property
    def is_closed(self) -> bool:
        return self._closed

    def close_all(self) -> None:
        self._closed = True
        targets = []
        acquired = self._lock.acquire(blocking=False)
        try:
            for subs in list(self._subs.values()):
                for queue in list(subs):
                    targets.append((queue, self._loops.get(queue)))
        except Exception:
            targets = []
        finally:
            if acquired:
                self._lock.release()
        sentinel = {"__sse_shutdown__": True}
        for queue, loop in targets:
            try:
                if loop is not None and not loop.is_closed() and loop.is_running():
                    loop.call_soon_threadsafe(queue.put_nowait, dict(sentinel))
                else:
                    queue.put_nowait(dict(sentinel))
            except Exception:
                pass

    def subscribe(self, account_id: int) -> asyncio.Queue:
        queue = asyncio.Queue()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            if loop is not None:
                self._loops[queue] = loop
            self._subs.setdefault(account_id, set()).add(queue)
        return queue

    def unsubscribe(self, account_id: int, queue) -> None:
        with self._lock:
            self._loops.pop(queue, None)
            subs = self._subs.get(account_id)
            if not subs:
                return
            subs.discard(queue)
            if not subs:
                self._subs.pop(account_id, None)

    def publish(self, account_id: int, dialog: dict) -> None:
        if not isinstance(dialog, dict):
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        with self._lock:
            targets = [
                (queue, self._loops.get(queue))
                for queue in list(self._subs.get(account_id, ()))
            ]
            if account_id != 0:
                targets.extend(
                    (queue, self._loops.get(queue))
                    for queue in list(self._subs.get(0, ()))
                )

        for queue, loop in targets:
            item = dict(dialog)
            if loop is not None and loop is not running_loop and not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, item)
            else:
                queue.put_nowait(item)

    def publish_event(self, account_id: int, event_name: str, payload: dict) -> None:
        self.publish(
            account_id,
            {
                "__sse_event__": str(event_name or "message"),
                "payload": dict(payload or {}),
            },
        )


def _watch_alive(app, account_id: int) -> bool:
    if account_id == 0:
        return any(
            t is not None and not t.done()
            for t in app.state.inbox_tasks.values()
        )
    task = app.state.inbox_tasks.get(account_id)
    return task is not None and not task.done()


def _sse(event: str, data) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def _dialog_sync_fingerprint(dialog: dict) -> tuple:
    return (
        int(dialog.get("unread_count") or 0),
        int(dialog.get("last_from_peer") or 0),
        str(dialog.get("last_message_at") or ""),
        str(dialog.get("last_message_preview") or ""),
        str(dialog.get("last_message_dir") or ""),
        int(dialog.get("read_outbox_max_id") or 0),
    )


async def _run_db_sync(conn, func, *args, **kwargs):
    if isinstance(conn, ThreadSafeConnection):
        def _locked_call():
            with locked_conn(conn):
                return func(*args, **kwargs)

        return await asyncio.to_thread(_locked_call)
    with locked_conn(conn):
        return func(*args, **kwargs)


def _filter_people_to_existing_or_crm(
    conn, account_id: int, people: list[dict]
) -> list[dict]:
    import re as _re

    if not people:
        return []
    existing_peer_ids = {
        int(r[0])
        for r in conn.execute(
            "SELECT peer_id FROM dialogs WHERE account_id = ? AND peer_id IS NOT NULL",
            (int(account_id),),
        ).fetchall()
    }
    crm_tg_ids = {
        int(r[0])
        for r in conn.execute(
            "SELECT telegram_user_id FROM leads WHERE telegram_user_id IS NOT NULL"
        ).fetchall()
    }
    crm_usernames: set[str] = set()
    for r in conn.execute(
        "SELECT username FROM leads WHERE username IS NOT NULL AND username != ''"
    ).fetchall():
        u = clean_tg_username_lookup(r[0])
        if u:
            crm_usernames.add(u)
    crm_phones: set[str] = set()
    for pr in conn.execute("SELECT phone FROM leads WHERE phone IS NOT NULL AND phone != ''").fetchall():
        dig = _re.sub(r"\D", "", str(pr[0] or ""))
        if len(dig) >= 7:
            crm_phones.add(dig[-15:])
    from app.db import is_recipient_contacted_outreach, is_vacancy_campaign_meta

    for rr in conn.execute(
        """
        SELECT cr.telegram_user_id, cr.username, cr.phone,
               cr.status, cr.current_step, cr.last_sent_at, cr.error_text,
               c.name AS camp_name, c.leadgen_sources_json AS camp_sources
        FROM campaign_recipients cr
        LEFT JOIN campaigns c ON c.id = cr.campaign_id
        WHERE cr.status IN ('in_progress', 'completed', 'replied', 'failed')
        """
    ).fetchall():
        if is_vacancy_campaign_meta(rr["camp_name"], rr["camp_sources"]):
            continue
        if not is_recipient_contacted_outreach(
            rr["status"], rr["current_step"], rr["last_sent_at"], rr["error_text"]
        ):
            continue
        if rr["telegram_user_id"] is not None:
            crm_tg_ids.add(int(rr["telegram_user_id"]))
        if rr["username"]:
            u = clean_tg_username_lookup(rr["username"])
            if u:
                crm_usernames.add(u)
        if rr["phone"]:
            dig = _re.sub(r"\D", "", str(rr["phone"] or ""))
            if len(dig) >= 7:
                crm_phones.add(dig[-15:])
    filtered = []
    for p in people:
        if not isinstance(p, dict):
            continue
        pid = p.get("telegram_user_id") if p.get("telegram_user_id") is not None else p.get("peer_id")
        try:
            pid_int = int(pid) if pid is not None else None
        except (TypeError, ValueError):
            pid_int = None
        uname = clean_tg_username_lookup(p.get("username"))
        p_dig = _re.sub(r"\D", "", str(p.get("phone") or ""))
        p_norm = p_dig[-15:] if len(p_dig) >= 7 else ""
        inelig, _ = is_ineligible_reply_notify_peer(
            conn,
            peer_id=pid_int,
            username=uname or None,
            phone=p.get("phone"),
            account_id=account_id,
            is_bot=bool(p.get("is_bot")),
        )
        if inelig:
            continue
        if (
            (pid_int is not None and (pid_int in existing_peer_ids or pid_int in crm_tg_ids))
            or (uname and uname in crm_usernames)
            or (p_norm and p_norm in crm_phones)
        ):
            filtered.append(p)
    return filtered


def _sync_and_publish_dialogs_sync(
    conn,
    account_id: int,
    people: list[dict],
    *,
    crm_only: bool = False,
    notify: bool = True,
):
    load_all = getattr(_inbox_mod, "_query_inbox_rows", None)
    if load_all is not None:
        before_rows = load_all(conn, account_id=account_id)
    else:
        before_rows = list_inbox(conn, account_id, "")
    before_map = {
        int(row["id"]): _dialog_sync_fingerprint(row)
        for row in before_rows
        if isinstance(row, dict) and row.get("id") is not None
    }
    effective_people = (
        _filter_people_to_existing_or_crm(conn, account_id, people)
        if crm_only
        else people
    )
    sync_inbox(conn, account_id, effective_people, notify=notify)
    res = sync_dialog_read_receipts(conn, account_id, people)
    if load_all is not None:
        after_rows = load_all(conn, account_id=account_id)
    else:
        after_rows = list_inbox(conn, account_id, "")
    changed = []
    for row in after_rows:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        did = int(row["id"])
        if did not in before_map or before_map[did] != _dialog_sync_fingerprint(row):
            changed.append(row)
    return res, changed


async def _sync_and_publish_dialogs(
    app,
    conn,
    account_id: int,
    people: list[dict],
    *,
    crm_only: bool = False,
    notify: bool = True,
):
    res, changed = await _run_db_sync(
        conn,
        lambda c: _sync_and_publish_dialogs_sync(
            c, account_id, people, crm_only=crm_only, notify=notify
        ),
        conn,
    )
    hub = getattr(app.state, "inbox_hub", None)
    if hub is not None:
        for row in changed:
            hub.publish(account_id, row)
    return res


def _is_dead_account_health(health: object) -> bool:
    return str(health or "active").strip().lower() in ("unauthorized", "banned")


async def ensure_private_inbox(app, account_id: int) -> None:
    # One successful pull per process. A later page open reads SQLite.
    synced = app.state.inbox_synced
    if account_id in synced:
        return
    async with app.state.inbox_sync_lock:
        if account_id in synced:
            return
        try:
            with locked_conn(app.state.conn):
                account = load_account(app.state.conn, account_id)
        except LookupError:
            return
        if account["status"] != "connected":
            return
        if _is_dead_account_health(account.get("health")):
            return
        if str(account.get("session_path") or "").startswith("data/sessions/demo"):
            synced.add(account_id)
            return
        is_live_tg = (
            not is_ephemeral_runtime()
            and isinstance(getattr(app.state, "gateway", None), (type(None), TelethonGateway))
        )
        existing_only_refresh = False
        if is_live_tg:
            with locked_conn(app.state.conn):
                total_dlg_cnt = app.state.conn.execute(
                    "SELECT COUNT(*) FROM dialogs WHERE account_id = ?",
                    (int(account_id),),
                ).fetchone()[0]
            if int(total_dlg_cnt or 0) > 0:
                # Refresh read watermarks quietly before watch catch_up() without ingesting non-CRM DMs or notifying.
                existing_only_refresh = True
        provider = str(account.get("provider") or "telegram").strip().lower()
        gateway = _resolve_app_gateway(app, provider)
        if gateway is None:
            return
        pull_limit = 250 if (existing_only_refresh or is_live_tg) else 30
        try:
            people = await gateway.load_inbox(
                account["session_path"], limit=pull_limit
            )
        except Exception:
            if existing_only_refresh:
                synced.add(account_id)
            return
        if not isinstance(people, list):
            if existing_only_refresh:
                synced.add(account_id)
            return
        try:
            await _sync_and_publish_dialogs(
                app,
                app.state.conn,
                account_id,
                people[:pull_limit],
                crm_only=bool(existing_only_refresh or is_live_tg),
                notify=not (existing_only_refresh or is_live_tg),
            )
        except (LookupError, ValueError):
            return
        except Exception:
            _runtime_logger.exception(
                "ensure_private_inbox dialog sync failed for account_id=%s", account_id
            )
            try:
                with locked_conn(app.state.conn):
                    if getattr(app.state.conn, "in_transaction", False):
                        app.state.conn.rollback()
            except Exception as rb_exc:
                _runtime_logger.warning(
                    "ensure_private_inbox rollback failed for account_id=%s: %s",
                    account_id,
                    rb_exc,
                )
            return
        synced.add(account_id)


async def start_account_watch(app, account_id: int) -> None:
    try:
        with locked_conn(app.state.conn):
            account = load_account(app.state.conn, account_id)
    except LookupError:
        return
    if account["status"] != "connected":
        return
    if _is_dead_account_health(account.get("health")):
        return
    if str(account.get("session_path") or "").startswith("data/sessions/demo") and isinstance(
        getattr(app.state, "gateway", None), (type(None), TelethonGateway)
    ):
        return
    if (
        not is_ephemeral_runtime()
        and os.getenv("ENABLE_TG_PERSISTENT_WATCHES") != "1"
        and isinstance(getattr(app.state, "gateway", None), (type(None), TelethonGateway))
    ):
        return
    provider = str(account.get("provider") or "telegram").strip().lower()
    gateway = _resolve_app_gateway(app, provider)
    if gateway is None:
        return
    await ensure_private_inbox(app, account_id)
    existing = app.state.inbox_tasks.get(account_id)
    if existing is not None and not existing.done():
        return
    session_path = account["session_path"]
    ready = listening_event(gateway, session_path)
    ready.clear()

    async def on_message(message):
        try:
            dialog = await _run_db_sync(
                app.state.conn, apply_incoming, app.state.conn, account_id, message
            )
        except ValueError:
            return
        app.state.inbox_hub.publish(account_id, dialog)
        if isinstance(dialog, dict) and dialog.get("lead_id") is not None:
            app.state.inbox_hub.publish_event(
                account_id,
                "notification",
                {"dialog_id": dialog.get("id"), "lead_id": dialog.get("lead_id"), "kind": "reply"},
            )

    async def on_outgoing(message):
        if not isinstance(message, dict):
            return
        apply_live_outgoing_fn = getattr(_inbox_mod, "apply_live_outgoing", None)
        if apply_live_outgoing_fn is None:
            return
        try:
            dialog = await _run_db_sync(
                app.state.conn, apply_live_outgoing_fn, app.state.conn, account_id, message
            )
        except Exception:
            return
        if isinstance(dialog, dict):
            app.state.inbox_hub.publish(account_id, dialog)

    async def on_read(payload):
        if not isinstance(payload, dict):
            return
        peer_id = payload.get("telegram_user_id")
        if peer_id is None:
            peer_id = payload.get("peer_id")
        if peer_id is None:
            return
        outbox_max = payload.get("read_outbox_max_id")
        if outbox_max is not None:
            try:
                await _run_db_sync(
                    app.state.conn,
                    apply_read_outbox_update,
                    app.state.conn,
                    account_id,
                    int(peer_id),
                    int(outbox_max),
                )

                def _load_updated_outbox_dialog():
                    row = app.state.conn.execute(
                        "SELECT id FROM dialogs WHERE account_id = ? AND peer_type = 'user' AND peer_id = ? LIMIT 1",
                        (int(account_id), int(peer_id)),
                    ).fetchone()
                    if row is None:
                        return None
                    return _load_dialog_public(app.state.conn, int(row["id"]))

                updated_dialog = await _run_db_sync(
                    app.state.conn, _load_updated_outbox_dialog
                )
                if isinstance(updated_dialog, dict):
                    app.state.inbox_hub.publish(account_id, updated_dialog)
            except Exception:
                pass
        inbox_max = payload.get("read_inbox_max_id")
        is_inbox_read = inbox_max is not None or (
            "unread_count" in payload and int(payload.get("unread_count") or 0) == 0
        )
        if is_inbox_read:
            apply_inbox_read_fn = getattr(_inbox_mod, "apply_inbox_read_update", None)
            if apply_inbox_read_fn is not None:
                try:
                    max_arg = int(inbox_max) if inbox_max is not None else None
                    updated = await _run_db_sync(
                        app.state.conn,
                        apply_inbox_read_fn,
                        app.state.conn,
                        account_id,
                        int(peer_id),
                        max_arg,
                    )
                except Exception:
                    updated = None
                if isinstance(updated, dict):
                    app.state.inbox_hub.publish(account_id, updated)

    async def runner():
        watch_kwargs = {}
        try:
            sig_params = inspect.signature(gateway.watch_private).parameters
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
            )
            if accepts_var_kw or "on_read" in sig_params:
                watch_kwargs["on_read"] = on_read
            if accepts_var_kw or "on_outgoing" in sig_params:
                watch_kwargs["on_outgoing"] = on_outgoing
        except (TypeError, ValueError):
            watch_kwargs = {"on_read": on_read, "on_outgoing": on_outgoing}
        while True:
            try:
                try:
                    await gateway.watch_private(session_path, on_message, **watch_kwargs)
                except TypeError as exc:
                    if "unexpected keyword argument" in str(exc):
                        await gateway.watch_private(session_path, on_message)
                    else:
                        raise
                _runtime_logger.warning(
                    "Watch disconnected normally for account_id=%s, scheduling reconnect...",
                    account_id,
                )
                if hasattr(gateway, "record_disconnect"):
                    gateway.record_disconnect(account_id, reason="watch_eof")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_low = f"{type(exc).__name__} {exc}".lower()
                if any(
                    fatal in err_low
                    for fatal in (
                        "unauthorized",
                        "auth_key_duplicated",
                        "authkeyduplicated",
                        "auth_key_unregistered",
                        "authkeyunregistered",
                        "authkeyinvalid",
                        "key is not registered",
                        "two different ip",
                        "sessionrevoked",
                        "deactivated",
                        "userdeactivated",
                    )
                ):
                    if hasattr(gateway, "record_disconnect"):
                        gateway.record_disconnect(account_id, reason="watch_fatal")
                    _runtime_logger.error(
                        "Permanent watch failure for account_id=%s: %s", account_id, exc
                    )
                    try:
                        await _run_db_sync(
                            app.state.conn,
                            record_account_health_transition,
                            app.state.conn,
                            account_id,
                            "unauthorized",
                            str(exc),
                        )
                        await _run_db_sync(
                            app.state.conn,
                            _outreach_mod._guard_failover_dead_account_pending,
                            app.state.conn,
                            account_id,
                        )
                    except Exception:
                        _runtime_logger.exception(
                            "Failed to persist unauthorized health for account_id=%s",
                            account_id,
                        )
                    return
                if hasattr(gateway, "record_disconnect"):
                    gateway.record_disconnect(account_id, reason=type(exc).__name__)
                _runtime_logger.warning(
                    "Transient watch disconnect for account_id=%s (%s), retrying...",
                    account_id,
                    exc,
                )
            retry_delay = float(getattr(app.state, "watch_retry_delay", 5.0) or 5.0)
            await asyncio.sleep(retry_delay)
            try:
                with locked_conn(app.state.conn):
                    refreshed = load_account(app.state.conn, account_id)
                if refreshed.get("status") != "connected" or _is_dead_account_health(
                    refreshed.get("health")
                ):
                    return
            except Exception:
                return

    task = asyncio.create_task(runner())
    app.state.inbox_tasks[account_id] = task
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
    except asyncio.TimeoutError:
        return


async def start_connected_watches(app) -> None:
    with locked_conn(app.state.conn):
        rows = app.state.conn.execute(
            "SELECT id, provider, health FROM accounts WHERE status = 'connected'"
        ).fetchall()
    for row in rows:
        if _is_dead_account_health(row["health"]):
            continue
        provider = str(row["provider"] or "telegram").strip().lower()
        if provider != "whatsapp" and _resolve_app_gateway(app, "telegram") is None:
            continue
        try:
            await start_account_watch(app, row["id"])
        except asyncio.CancelledError:
            raise
        except Exception:
            _runtime_logger.exception(
                "start_account_watch failed for account_id=%s during boot", row["id"]
            )
    tg_gw = _resolve_app_gateway(app, "telegram")
    if tg_gw is not None or is_public_avatar_fetch_enabled():
        prev_warm = getattr(app.state, "avatar_warm_task", None)
        if prev_warm is None or prev_warm.done():
            app.state.avatar_warm_task = asyncio.create_task(
                warm_recent_dialog_avatars(app.state.conn, tg_gw, limit=120, delay_sec=0.08)
            )


async def stop_inbox_watches(app) -> None:
    warm_task = getattr(app.state, "avatar_warm_task", None)
    if warm_task is not None and not warm_task.done():
        warm_task.cancel()
        try:
            await warm_task
        except asyncio.CancelledError:
            _runtime_logger.debug("avatar_warm_task cancelled on shutdown")
        except Exception as exc:
            _runtime_logger.debug("avatar_warm_task stop failed: %s", exc)
    app.state.avatar_warm_task = None
    await stop_avatar_warm_tasks()
    tasks = list(app.state.inbox_tasks.values())
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    app.state.inbox_tasks.clear()
    for gw in (
        getattr(app.state, "gateway", None),
        getattr(app.state, "wa_gateway", None),
    ):
        if gw is not None and hasattr(gw, "close_all"):
            try:
                await gw.close_all()
            except Exception:
                pass
    app.state.gateway = None


async def sync_live_tg_read_receipts_once(
    app: FastAPI, *, account_id: int | None = None, limit: int = 60
) -> dict:
    gateway = _resolve_app_gateway(app, "telegram")
    if gateway is None or not hasattr(gateway, "load_inbox"):
        return {"ok": False, "synced_accounts": 0, "updated_recipients": 0}
    conn = app.state.conn
    with locked_conn(conn):
        if account_id is not None:
            acc_rows = conn.execute(
                "SELECT id, session_path, provider, status, health FROM accounts WHERE id = ? AND status = 'connected'",
                (int(account_id),),
            ).fetchall()
        else:
            acc_rows = conn.execute(
                "SELECT id, session_path, provider, status, health FROM accounts WHERE status = 'connected' ORDER BY id"
            ).fetchall()
    tg_accs = [
        r
        for r in acc_rows
        if str(r["provider"] or "telegram").strip().lower() == "telegram"
        and not _is_dead_account_health(r["health"])
        and not str(r["session_path"] or "").startswith("data/sessions/demo")
    ]
    synced_accs = 0
    updated_recs = 0
    for acc in tg_accs:
        aid = int(acc["id"])
        try:
            people = await gateway.load_inbox(acc["session_path"], limit=limit)
        except Exception:
            continue
        if not isinstance(people, list):
            continue
        try:
            res = await _sync_and_publish_dialogs(
                app, conn, aid, people[:limit], crm_only=True
            )
            synced_accs += 1
            if isinstance(res, dict):
                updated_recs += int(res.get("updated_recipients") or 0)
            else:
                updated_recs += int(res or 0)
        except Exception:
            continue
    return {
        "ok": True,
        "synced_accounts": synced_accs,
        "updated_recipients": updated_recs,
    }


async def sync_crm_dialog_messages_backfill_once(
    app: FastAPI, *, account_id: int | None = None, max_dialogs: int = 25
) -> dict:
    gateway = _resolve_app_gateway(app, "telegram")
    if gateway is None or not hasattr(gateway, "fetch_messages"):
        return {"ok": False, "checked": 0, "backfilled": 0}
    conn = getattr(app.state, "conn", None)
    if conn is None:
        return {"ok": False, "checked": 0, "backfilled": 0}
    cap_dialogs = max(0, int(max_dialogs or 0))
    if cap_dialogs <= 0:
        return {"ok": True, "checked": 0, "backfilled": 0}

    attempted = getattr(app.state, "backfill_attempted_at", None)
    if not isinstance(attempted, dict):
        attempted = {}
        app.state.backfill_attempted_at = attempted

    now_mono = time.monotonic()
    if len(attempted) > 4096:
        expired = [k for k, ts in attempted.items() if (now_mono - ts) >= 600.0]
        for k in expired:
            attempted.pop(k, None)
        if len(attempted) > 4096:
            attempted.clear()

    is_real_or_none_gw = isinstance(gateway, (type(None), TelethonGateway))
    target_aid = int(account_id) if (account_id is not None and int(account_id) != 0) else None

    def _select_backfill_candidates(c) -> list[dict]:
        if target_aid is not None:
            acc_rows = c.execute(
                "SELECT id, session_path, provider, status, health FROM accounts WHERE id = ? AND status = 'connected'",
                (target_aid,),
            ).fetchall()
        else:
            acc_rows = c.execute(
                "SELECT id, session_path, provider, status, health FROM accounts WHERE status = 'connected' ORDER BY id"
            ).fetchall()
        readable_acc_ids = {
            int(r["id"])
            for r in acc_rows
            if str(r["provider"] or "telegram").strip().lower() == "telegram"
            and not _is_dead_account_health(r["health"])
            and not (
                is_real_or_none_gw
                and str(r["session_path"] or "").startswith("data/sessions/demo")
            )
        }
        if not readable_acc_ids:
            return []

        all_rows = _query_inbox_rows(c, account_id=target_aid or 0, crm_only=False)
        crm_rows = _filter_crm_only_rows(c, all_rows)
        eligible_rows = [
            r
            for r in crm_rows
            if r.get("id") is not None and int(r.get("account_id") or 0) in readable_acc_ids
        ]
        if not eligible_rows:
            return []

        msg_stats: dict[int, tuple[int, str]] = {}
        cand_dids = [int(r["id"]) for r in eligible_rows]
        for start in range(0, len(cand_dids), 400):
            chunk = cand_dids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for mr in c.execute(
                f"""
                SELECT dialog_id,
                       COUNT(*) AS msg_cnt,
                       MAX(REPLACE(COALESCE(sent_at, ''), ' ', 'T')) AS max_msg_at
                FROM messages
                WHERE dialog_id IN ({ph})
                GROUP BY dialog_id
                """,
                chunk,
            ).fetchall():
                msg_stats[int(mr["dialog_id"])] = (
                    int(mr["msg_cnt"] or 0),
                    str(mr["max_msg_at"] or ""),
                )

        picked: list[dict] = []
        for r in eligible_rows:
            did = int(r["id"])
            aid = int(r["account_id"])
            msg_cnt, raw_max_msg_at = msg_stats.get(did, (0, ""))
            norm_max_msg_at = _norm_ts(raw_max_msg_at)
            raw_last_at = str(r.get("last_message_at") or "").strip()
            norm_last_at = _norm_ts(raw_last_at)
            has_snap = bool(
                str(r.get("last_message_preview") or "").strip() or norm_last_at
            )
            needs_backfill = (msg_cnt == 0 and has_snap) or (
                bool(norm_last_at) and norm_last_at > norm_max_msg_at
            )
            if not needs_backfill:
                continue
            prev_attempt = attempted.get((did, norm_last_at))
            if prev_attempt is not None and (now_mono - prev_attempt) < 600.0:
                continue
            picked.append(
                {
                    "id": did,
                    "account_id": aid,
                    "msg_cnt": msg_cnt,
                    "norm_max_msg_at": norm_max_msg_at,
                    "norm_last_at": norm_last_at,
                }
            )
        picked.sort(key=lambda item: (item["norm_last_at"], item["id"]), reverse=True)
        return picked[:cap_dialogs]

    try:
        candidates = await _run_db_sync(conn, _select_backfill_candidates, conn)
    except LookupError:
        return {"ok": True, "checked": 0, "backfilled": 0}

    checked = 0
    backfilled = 0
    hub = getattr(app.state, "inbox_hub", None)
    for item in candidates:
        did = int(item["id"])
        aid = int(item["account_id"])
        norm_last_at = item["norm_last_at"]
        checked += 1
        attempted[(did, norm_last_at)] = time.monotonic()
        before_cnt = int(item["msg_cnt"])
        before_max = item["norm_max_msg_at"]
        try:
            await get_thread(conn, did, gateway, 50)
        except Exception:
            continue

        def _reload_dialog_state(c):
            row_stats = c.execute(
                "SELECT COUNT(*) AS cnt, MAX(REPLACE(COALESCE(sent_at, ''), ' ', 'T')) AS max_at FROM messages WHERE dialog_id = ?",
                (did,),
            ).fetchone()
            after_cnt = int(row_stats["cnt"] or 0) if row_stats is not None else 0
            after_max = _norm_ts(row_stats["max_at"]) if row_stats is not None else ""
            dlg_pub = _load_dialog_public(c, did)
            return after_cnt, after_max, dlg_pub

        try:
            after_cnt, after_max, dlg_pub = await _run_db_sync(
                conn, _reload_dialog_state, conn
            )
        except Exception:
            continue
        if after_cnt > before_cnt or (after_max and after_max > before_max):
            backfilled += 1
            if hub is not None and isinstance(dlg_pub, dict):
                hub.publish(aid, dlg_pub)

    return {"ok": True, "checked": checked, "backfilled": backfilled}


def _heal_crm_hygiene_locked(conn) -> dict:
    with locked_conn(conn):
        return _heal_crm_hygiene_safe(conn)


async def autopilot_loop(app: FastAPI, interval_seconds: float = 30.0) -> None:
    tick_counter = 0
    read_cursor = 0
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            tick_counter += 1
            if isinstance(app.state.conn, ThreadSafeConnection):
                hygiene_healed = await asyncio.to_thread(
                    _heal_crm_hygiene_locked, app.state.conn
                )
            else:
                with locked_conn(app.state.conn):
                    hygiene_healed = _heal_crm_hygiene_safe(app.state.conn)
            healed_dirty = isinstance(hygiene_healed, dict) and (
                int(hygiene_healed.get("quarantined_recipients") or 0)
                + int(hygiene_healed.get("quarantined_leads") or 0)
                + int(hygiene_healed.get("sanitized_leads") or 0)
                > 0
            )
            maybe_coro = run_autopilot_tick(
                app.state.conn,
                gateway=_resolve_app_gateway(app, "telegram"),
                wa_gateway=_resolve_app_gateway(app, "whatsapp"),
            )
            tick_res = (
                await maybe_coro if inspect.isawaitable(maybe_coro) else maybe_coro
            )
            app.state.autopilot_last_tick_at = utc_now()
            dirty = healed_dirty or (
                isinstance(tick_res, dict) and int(tick_res.get("sent") or 0) > 0
            )
            if tick_counter % 2 == 1:
                try:
                    sla_opener = getattr(app.state, "digest_opener", None) or getattr(
                        app.state, "bot_opener", None
                    )
                    if isinstance(app.state.conn, ThreadSafeConnection):
                        sla_res = await asyncio.to_thread(
                            send_sla_breach_alerts,
                            app.state.conn,
                            opener=sla_opener,
                        )
                    else:
                        sla_res = send_sla_breach_alerts(
                            app.state.conn,
                            opener=sla_opener,
                        )
                    if isinstance(sla_res, dict) and int(sla_res.get("sent") or 0) > 0:
                        dirty = True
                except Exception:
                    _runtime_logger.exception("send_sla_breach_alerts failed")
            if tick_counter % 10 == 0:
                slo_watchdog_fn = getattr(_outreach_mod, "check_outreach_slo_watchdog", None)
                if callable(slo_watchdog_fn):
                    try:
                        if isinstance(
                            app.state.conn, ThreadSafeConnection
                        ) and not inspect.iscoroutinefunction(slo_watchdog_fn):
                            await asyncio.to_thread(slo_watchdog_fn, app.state.conn)
                        else:
                            maybe_wd = slo_watchdog_fn(app.state.conn)
                            if inspect.isawaitable(maybe_wd):
                                await maybe_wd
                    except Exception:
                        _runtime_logger.exception("check_outreach_slo_watchdog failed")
            if tick_counter % 2 == 0 and not is_ephemeral_runtime():
                with locked_conn(app.state.conn):
                    tg_rows = app.state.conn.execute(
                        "SELECT id, session_path, provider, health FROM accounts WHERE status = 'connected' ORDER BY id"
                    ).fetchall()
                tg_ids = [
                    int(r["id"])
                    for r in tg_rows
                    if str(r["provider"] or "telegram").strip().lower() == "telegram"
                    and not _is_dead_account_health(r["health"])
                    and not str(r["session_path"] or "").startswith("data/sessions/demo")
                ]
                if tg_ids:
                    aid = tg_ids[read_cursor % len(tg_ids)]
                    read_cursor += 1
                    rr = await sync_live_tg_read_receipts_once(app, account_id=aid, limit=200)
                    if int(rr.get("updated_recipients") or 0) > 0:
                        dirty = True
                    bf = await sync_crm_dialog_messages_backfill_once(
                        app, account_id=aid, max_dialogs=15
                    )
                    if int(bf.get("backfilled") or 0) > 0:
                        dirty = True
            if dirty:
                app.state._db_write_seq = int(getattr(app.state, "_db_write_seq", 0)) + 1
                app.state._analytics_write_seq = (
                    int(getattr(app.state, "_analytics_write_seq", 0)) + 1
                )
                from app.cloud_persistence import schedule_cloud_backup

                schedule_cloud_backup(app)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            try:
                with locked_conn(app.state.conn):
                    if getattr(app.state.conn, "in_transaction", False):
                        app.state.conn.rollback()
            except Exception as rb_exc:
                _runtime_logger.warning("autopilot_loop rollback after error failed: %s", rb_exc)
            app.state.autopilot_error_count = (
                int(getattr(app.state, "autopilot_error_count", 0) or 0) + 1
            )
            app.state.autopilot_last_error = f"{type(exc).__name__}: {exc}"
            _runtime_logger.exception("autopilot_loop tick failed")
            continue


async def start_autopilot_loop(app: FastAPI) -> None:
    with locked_conn(getattr(app.state, "conn", None)):
        enable = should_enable_live_tg_runtime(
            getattr(app.state, "conn", None), getattr(app.state, "gateway", None)
        )
    if not enable and not is_ephemeral_runtime():
        return
    existing = getattr(app.state, "autopilot_task", None)
    if existing is not None and not existing.done():
        return
    interval = float(getattr(app.state, "autopilot_interval", 30.0) or 30.0)
    app.state.autopilot_task = asyncio.create_task(autopilot_loop(app, interval))


async def stop_autopilot_loop(app: FastAPI) -> None:
    task = getattr(app.state, "autopilot_task", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        app.state.autopilot_task = None


async def _tg_lease_heartbeat_loop(app: FastAPI) -> None:
    from app.cloud_persistence import (
        check_tg_runtime_lease_owned,
        release_tg_local_lock,
        wait_and_acquire_tg_runtime_lease,
        write_tg_runtime_lease,
    )

    is_vps_canonical = os.getenv("CRMTG_VPS_RUNTIME", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    while True:
        try:
            await asyncio.sleep(20.0)
            owned = await asyncio.to_thread(check_tg_runtime_lease_owned, None)
            if not owned:
                # Strictly close all local MTProto sessions BEFORE attempting any re-acquisition
                # so split-brain window is 0s even on canonical VPS host.
                app.state.tg_lease_ready = False
                await stop_autopilot_loop(app)
                await stop_inbox_watches(app)
                app.state.gateway = None
                await asyncio.to_thread(release_tg_local_lock)
                if not is_vps_canonical:
                    return
                reacquired = bool(
                    await asyncio.to_thread(
                        wait_and_acquire_tg_runtime_lease,
                        None,
                        max_wait_seconds=10.0,
                    )
                )
                if reacquired:
                    app.state.tg_lease_ready = True
                    try:
                        await start_autopilot_loop(app)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _runtime_logger.exception("start_autopilot_loop failed after lease reacquire")
                    try:
                        await start_connected_watches(app)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _runtime_logger.exception("start_connected_watches failed after lease reacquire")
                continue
            await asyncio.to_thread(
                write_tg_runtime_lease, released=False, conn=None
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _runtime_logger.warning("tg_lease_heartbeat_loop error: %s", exc)
            continue


def create_app(conn=None, gateway=None, wa_gateway=None) -> FastAPI:
    load_env_file()

    async def _leased_tg_runtime_boot(app: FastAPI) -> None:
        from app.cloud_persistence import (
            _resolve_r2_config,
            acquire_tg_local_lock,
            schedule_cloud_backup,
            wait_and_acquire_tg_runtime_lease,
        )

        is_vps_canonical = os.getenv("CRMTG_VPS_RUNTIME", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        has_r2 = _resolve_r2_config(getattr(app.state, "conn", None)) is not None
        acquired = True
        if has_r2:
            try:
                acquired = bool(
                    await asyncio.to_thread(wait_and_acquire_tg_runtime_lease, None)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _runtime_logger.error("Failed acquiring R2 TG lease on boot: %s", exc)
                acquired = False
        else:
            try:
                acquired = bool(await asyncio.to_thread(acquire_tg_local_lock))
            except Exception as exc:
                _runtime_logger.error("Failed acquiring local TG OS lock on boot: %s", exc)
                acquired = False
        if not acquired:
            app.state.tg_lease_ready = False
            app.state.gateway = None
            _runtime_logger.warning(
                "Another host or local process holds active TG runtime lease/lock; refusing to start local TG sessions to prevent AUTH_KEY_DUPLICATED."
            )
            if is_vps_canonical:
                app.state.tg_lease_heartbeat_task = asyncio.create_task(
                    _tg_lease_heartbeat_loop(app)
                )
            return
        app.state.tg_lease_ready = True
        if getattr(app.state, "_needs_initial_session_backup", False):
            app.state._needs_initial_session_backup = False
            schedule_cloud_backup(app, delay_seconds=3.0)
        app.state.tg_lease_heartbeat_task = asyncio.create_task(
            _tg_lease_heartbeat_loop(app)
        )
        try:
            await start_autopilot_loop(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            _runtime_logger.exception("start_autopilot_loop failed during TG runtime boot")
        try:
            await start_connected_watches(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            _runtime_logger.exception("start_connected_watches failed during TG runtime boot")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        live_tg_enabled = False
        ephemeral = is_ephemeral_runtime()
        if ephemeral or gateway is not None:
            if os.getenv("DISABLE_TG_WATCHES") != "1":
                if ephemeral or not isinstance(gateway, (type(None), TelethonGateway)):
                    await start_connected_watches(app)
                else:
                    asyncio.create_task(start_connected_watches(app))
                await start_autopilot_loop(app)
        elif should_enable_live_tg_runtime(app.state.conn, gateway):
            from app.cloud_persistence import _resolve_r2_config

            live_tg_enabled = True
            if _resolve_r2_config(app.state.conn) is not None:
                app.state.tg_lease_ready = False
            app.state.tg_lease_boot_task = asyncio.create_task(
                _leased_tg_runtime_boot(app)
            )
        if not live_tg_enabled and getattr(app.state, "_needs_initial_session_backup", False):
            app.state._needs_initial_session_backup = False
            from app.cloud_persistence import schedule_cloud_backup

            schedule_cloud_backup(app, delay_seconds=3.0)
        if not ephemeral and is_public_avatar_fetch_enabled():
            prev_warm = getattr(app.state, "avatar_warm_task", None)
            if prev_warm is None or prev_warm.done():
                app.state.avatar_warm_task = asyncio.create_task(
                    warm_recent_dialog_avatars(
                        app.state.conn,
                        _resolve_app_gateway(app, "telegram"),
                        limit=120,
                        delay_sec=0.08,
                    )
                )
        prev_sigterm = None
        installed_sigterm = False
        if threading.current_thread() is threading.main_thread():
            try:
                prev_sigterm = signal.getsignal(signal.SIGTERM)
                if callable(prev_sigterm):
                    def _graceful_sse_sigterm(signum, frame, _prev=prev_sigterm):
                        hub_obj = getattr(app.state, "inbox_hub", None)
                        if hub_obj is not None and hasattr(hub_obj, "close_all"):
                            try:
                                hub_obj.close_all()
                            except Exception:
                                pass
                        return _prev(signum, frame)

                    signal.signal(signal.SIGTERM, _graceful_sse_sigterm)
                    installed_sigterm = True
            except Exception:
                installed_sigterm = False
        try:
            yield
        finally:
            hub_obj = getattr(app.state, "inbox_hub", None)
            if hub_obj is not None and hasattr(hub_obj, "close_all"):
                try:
                    hub_obj.close_all()
                except Exception:
                    pass
            if installed_sigterm and threading.current_thread() is threading.main_thread():
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except Exception:
                    pass
            boot_t = getattr(app.state, "tg_lease_boot_task", None)
            if boot_t is not None:
                boot_t.cancel()
                try:
                    await boot_t
                except (asyncio.CancelledError, Exception):
                    pass
                app.state.tg_lease_boot_task = None
            await stop_autopilot_loop(app)
            await stop_inbox_watches(app)
            batch_tasks = list(getattr(app.state, "_batch_scrape_tasks", set()) or ())
            for bt_task in batch_tasks:
                if bt_task is not None and not bt_task.done():
                    bt_task.cancel()
                    try:
                        await bt_task
                    except (asyncio.CancelledError, Exception) as exc:
                        _runtime_logger.debug("Batch scrape task cancelled on shutdown: %s", exc)
            hb_t = getattr(app.state, "tg_lease_heartbeat_task", None)
            if hb_t is not None:
                hb_t.cancel()
                try:
                    await hb_t
                except (asyncio.CancelledError, Exception):
                    pass
                app.state.tg_lease_heartbeat_task = None
            for b_attr in ("_cloud_backup_task", "cloud_backup_task"):
                bt = getattr(app.state, b_attr, None)
                if bt is not None and not bt.done():
                    try:
                        await asyncio.wait_for(bt, timeout=10.0)
                    except (asyncio.CancelledError, Exception):
                        pass
            try:
                obt = getattr(_outreach_mod, "_CLOUD_BACKUP_BG_TASK", None)
                if obt is not None and not obt.done():
                    await asyncio.wait_for(obt, timeout=10.0)
            except (asyncio.CancelledError, Exception):
                pass
            try:
                from app.security import close_auth_connection

                close_auth_connection(app)
            except Exception:
                pass
            if live_tg_enabled and not is_ephemeral_runtime():
                if (
                    os.getenv("CLOUD_BACKUP_ENABLED", "1").strip().lower()
                    not in ("0", "false", "no", "off")
                ):
                    try:
                        from app.cloud_persistence import release_tg_runtime_lease

                        await asyncio.to_thread(release_tg_runtime_lease, None)
                    except Exception:
                        pass
                else:
                    try:
                        from app.cloud_persistence import release_tg_local_lock

                        await asyncio.to_thread(release_tg_local_lock)
                    except Exception:
                        pass

    app = FastAPI(title="CRM Telegram", lifespan=lifespan)
    cloud_backup_enabled = (
        os.getenv("CLOUD_BACKUP_ENABLED", "1").strip().lower()
        not in ("0", "false", "no", "off")
    )
    if (
        conn is None
        and not is_ephemeral_runtime()
        and cloud_backup_enabled
    ):
        try:
            from app.cloud_persistence import restore_from_cloud

            restore_from_cloud()
        except Exception:
            pass
    if conn is None:
        conn = connect()
    init_db(conn)
    ensure_funnel_columns(conn)
    needs_initial_session_backup = False
    if (
        not is_ephemeral_runtime()
        and cloud_backup_enabled
    ):
        restore_disk_sessions(conn)
        if os.getenv("BOOTSTRAP_PROD_SNAPSHOT", "").strip().lower() in ("1", "true", "yes"):
            from app.db import bootstrap_prod_snapshot

            bootstrap_prod_snapshot(conn)
        try:
            from app.cloud_persistence import _resolve_r2_config

            if _resolve_r2_config(conn) is not None:
                has_str = conn.execute(
                    "SELECT 1 FROM accounts WHERE session_string IS NOT NULL LIMIT 1"
                ).fetchone()
                has_mig = conn.execute(
                    "SELECT 1 FROM kv_settings WHERE key IN ('freeze_legacy_1300_and_scrub_creatoros_v1', 'repair_truncated_step1_and_freeze_yesterday_v2', 'purge_offline_non_icp_contacts_v3') LIMIT 1"
                ).fetchone()
                if has_str is not None or has_mig is not None:
                    needs_initial_session_backup = True
        except Exception:
            pass
    with locked_conn(conn):
        _heal_crm_hygiene_safe(conn)
    app.state.conn = conn
    app.state.gateway = gateway
    app.state.wa_gateway = wa_gateway
    app.state.inbox_hub = InboxHub()
    app.state.inbox_tasks = {}
    app.state.inbox_synced = set()
    app.state.inbox_sync_lock = asyncio.Lock()
    app.state.backfill_attempted_at = {}
    app.state.tg_lease_ready = True
    app.state.tg_lease_boot_task = None
    app.state.tg_lease_heartbeat_task = None
    app.state.autopilot_error_count = 0
    app.state.autopilot_last_error = None
    app.state.autopilot_last_tick_at = None
    app.state._batch_scrape_jobs = []
    app.state._batch_scrape_tasks = set()
    app.state._batch_scrape_runner = None
    app.state._db_write_seq = 0
    app.state._analytics_write_seq = 0
    app.state._analytics_refresh_inflight = set()
    app.state._analytics_bg_tasks = set()
    app.state._needs_initial_session_backup = needs_initial_session_backup
    if needs_initial_session_backup:
        from app.cloud_persistence import schedule_cloud_backup

        schedule_cloud_backup(app, delay_seconds=3.0)

    @app.middleware("http")
    async def _cloud_persistence_middleware(request: Request, call_next):
        response = await call_next(request)
        req_path = request.url.path
        if (
            request.method in ("POST", "PATCH", "PUT", "DELETE")
            and response.status_code < 400
            and not req_path.startswith("/api/test")
            and not req_path.startswith("/api/auth/")
            and not req_path.endswith(("/presence", "/typing"))
        ):
            request.app.state._db_write_seq = (
                int(getattr(request.app.state, "_db_write_seq", 0)) + 1
            )
            if not req_path.endswith(("/notes", "/read")) and not req_path.startswith(
                "/api/snippets"
            ):
                request.app.state._analytics_write_seq = (
                    int(getattr(request.app.state, "_analytics_write_seq", 0)) + 1
                )
            from app.cloud_persistence import schedule_cloud_backup

            schedule_cloud_backup(request.app)
        elif (
            request.method in ("GET", "HEAD")
            and response.status_code == 200
            and req_path.startswith("/static/")
            and request.query_params.get("v")
            and "cache-control" not in response.headers
        ):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    from app.security import (
        _PUBLIC_EXACT_PATHS,
        has_valid_bot_webhook_secret,
        has_valid_mcp_api_key,
        is_auth_enforced,
        register_security_middleware,
    )

    _PUBLIC_EXACT_PATHS.add("/sw-inbox.js")
    _PUBLIC_EXACT_PATHS.add("/api/webhooks/calcom")
    _PUBLIC_EXACT_PATHS.add("/api/webhooks/waha")
    register_security_middleware(app)

    def _resolve_db_file_path(conn_obj) -> str | None:
        if conn_obj is None:
            return None
        try:
            with locked_conn(conn_obj):
                rows = conn_obj.execute("PRAGMA database_list").fetchall()
            for r in rows:
                name = r[1] if not isinstance(r, dict) else r.get("name")
                file_p = r[2] if not isinstance(r, dict) else r.get("file")
                if name == "main" and file_p and str(file_p) != ":memory:":
                    return str(file_p)
        except Exception:
            return None
        return None

    app.state._db_file_path = _resolve_db_file_path(conn)

    def _call_isolated_db(conn_obj, func, *args, **kwargs):
        db_file = _resolve_db_file_path(conn_obj)
        if not db_file:
            return _call(func, conn_obj, *args, **kwargs)
        iso_conn = connect(db_file)
        try:
            return _call(func, iso_conn, *args, **kwargs)
        finally:
            try:
                iso_conn.close()
            except Exception:
                pass

    @app.get("/api/health")
    def api_health(request: Request, deep: int = 0):
        if deep and is_auth_enforced():
            from app.crm_auth import resolve_request_crm_user
            from app.security import is_strict_loopback_direct

            authed = has_valid_mcp_api_key(request) or is_strict_loopback_direct(request)
            if not authed:
                conn_chk = getattr(request.app.state, "conn", None)
                if conn_chk is not None:
                    with locked_conn(conn_chk):
                        authed = resolve_request_crm_user(conn_chk, request) is not None
            if not authed:
                raise HTTPException(
                    status_code=401, detail="Требуется авторизация для deep health"
                )
        conn_obj = getattr(request.app.state, "conn", None)
        db_ok = False
        active_accounts = 0
        healthy_accounts = 0
        account_pool: dict = {
            "connected_accounts": 0,
            "active_accounts": 0,
            "daily_pool": 0,
            "sent_today": 0,
            "remaining_today": 0,
            "frozen_accounts": 0,
            "cooldown_accounts": 0,
            "offline_accounts": 0,
            "dead_accounts": 0,
            "rotating_proxy_count": 0,
            "rotating_proxy_accounts": [],
        }
        running_campaigns = 0
        pending_step1_total = 0
        reply_alert_guard_ok = True
        false_reply_alerts_24h = 0
        hygiene_audit: dict = {"ok": True}
        leadgen_readiness: dict = {"ok": True, "missing_components": []}
        try:
            db_file = getattr(request.app.state, "_db_file_path", None)
            if not deep and db_file and str(db_file) != ":memory:":
                db_uri = f"{Path(str(db_file)).resolve().as_uri()}?mode=ro"
                with closing(sqlite3.connect(db_uri, uri=True, timeout=1.0)) as ro_conn:
                    ro_conn.execute("SELECT 1").fetchone()
                db_ok = True
            elif conn_obj is not None:
                with locked_conn(conn_obj):
                    conn_obj.execute("SELECT 1").fetchone()
                    db_ok = True
                    if deep:
                        from app.accounts import compute_account_pool_summary

                        account_pool = compute_account_pool_summary(conn_obj)
                        active_accounts = int(account_pool["connected_accounts"])
                        healthy_accounts = int(account_pool["active_accounts"])
                        rc_row = conn_obj.execute(
                            "SELECT COUNT(*) AS cnt FROM campaigns WHERE status = 'running'"
                        ).fetchone()
                        if rc_row is not None:
                            running_campaigns = int(rc_row["cnt"] or 0)
                        p1_row = conn_obj.execute(
                            """
                            SELECT COUNT(*) AS cnt
                            FROM campaign_recipients cr
                            JOIN campaigns c ON c.id = cr.campaign_id
                            WHERE c.status = 'running'
                              AND cr.status = 'pending'
                              AND COALESCE(cr.current_step, 0) = 0
                            """
                        ).fetchone()
                        if p1_row is not None:
                            pending_step1_total = int(p1_row["cnt"] or 0)
                        from app.digest import audit_reply_notifications

                        notif_audit = audit_reply_notifications(conn_obj, since_hours=24)
                        false_reply_alerts_24h = int(notif_audit["false_notification_count"])
                        reply_alert_guard_ok = false_reply_alerts_24h == 0
                        hygiene_audit = _audit_crm_hygiene_safe(conn_obj)
                        leadgen_readiness = _audit_server_leadgen_readiness_safe(conn_obj)
        except Exception as exc:
            return Response(
                content=json.dumps(
                    {"ok": False, "status": "unhealthy", "db_ok": False, "error": str(exc)}
                ),
                status_code=503,
                media_type="application/json",
            )
        payload = {"ok": True, "status": "healthy", "db_ok": db_ok}
        if deep:
            from app.cloud_persistence import INSTANCE_ID, get_last_seen_tg_lease_owner

            ap_task = getattr(request.app.state, "autopilot_task", None)
            inbox_tasks = getattr(request.app.state, "inbox_tasks", None) or {}
            active_watches = sum(
                1 for t in inbox_tasks.values() if t is not None and not t.done()
            )
            gw_obj = getattr(request.app.state, "gateway", None)
            if gw_obj is not None and hasattr(gw_obj, "get_telemetry"):
                gw_tel = gw_obj.get_telemetry()
            else:
                gw_tel = {
                    "disconnects_1h_by_account": {},
                    "disconnects_1h_total": 0,
                    "leaked_tasks_1h": 0,
                    "connected_clients": 0,
                }
            tg_lease_ready = bool(getattr(request.app.state, "tg_lease_ready", True))
            tg_lease_owner = get_last_seen_tg_lease_owner() or (
                INSTANCE_ID if tg_lease_ready else None
            )
            payload.update(
                {
                    "tg_lease_ready": tg_lease_ready,
                    "tg_lease_owner": tg_lease_owner,
                    "active_watches": active_watches,
                    "disconnects_1h_by_account": gw_tel["disconnects_1h_by_account"],
                    "disconnects_1h_total": int(gw_tel["disconnects_1h_total"]),
                    "leaked_tasks_1h": int(gw_tel["leaked_tasks_1h"]),
                    "autopilot_running": bool(ap_task is not None and not ap_task.done()),
                    "autopilot_error_count": int(
                        getattr(request.app.state, "autopilot_error_count", 0) or 0
                    ),
                    "autopilot_last_error": getattr(
                        request.app.state, "autopilot_last_error", None
                    ),
                    "autopilot_last_tick_at": getattr(
                        request.app.state, "autopilot_last_tick_at", None
                    ),
                    "active_accounts": active_accounts,
                    "healthy_accounts": healthy_accounts,
                    "send_eligible_accounts": int(account_pool["active_accounts"]),
                    "daily_pool": int(account_pool["daily_pool"]),
                    "account_pool": account_pool,
                    "running_campaigns": running_campaigns,
                    "pending_step1_total": pending_step1_total,
                    "reply_alert_guard_ok": reply_alert_guard_ok,
                    "false_reply_alerts_24h": false_reply_alerts_24h,
                    "icp_hygiene_ok": bool(hygiene_audit.get("ok", True)),
                    "active_junk_recipients": int(
                        hygiene_audit.get("active_junk_recipient_count", 0)
                    ),
                    "active_junk_leads": int(
                        hygiene_audit.get("active_junk_lead_count", 0)
                    ),
                    "contactless_leads": int(
                        hygiene_audit.get("contactless_lead_count", 0)
                    ),
                    "leadgen_ready": bool(leadgen_readiness.get("ok", True)),
                    "leadgen_readiness": leadgen_readiness,
                    "leadgen_campaigns": leadgen_readiness.get("campaigns") or [],
                    "campaigns_starved": leadgen_readiness.get("campaigns_starved") or [],
                    "leadgen_starvation_alert": bool(leadgen_readiness.get("starvation_alert", False)),
                    "tg_bridged_zero_streak": int(leadgen_readiness.get("tg_bridged_zero_streak") or 0),
                    "static_dump_alert": bool(leadgen_readiness.get("static_dump_alert", False)),
                }
            )
        return payload

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots_txt():
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

    @app.get("/design/tokens.css")
    def design_tokens(request: Request):
        cache_ctrl = (
            "public, max-age=31536000, immutable"
            if request.query_params.get("v")
            else "public, max-age=3600"
        )
        return FileResponse(
            ROOT / "replica" / "design" / "tokens.css",
            media_type="text/css",
            headers={"Cache-Control": cache_ctrl},
        )

    @app.get("/sw-inbox.js")
    def inbox_service_worker():
        sw_path = BASE / "static" / "sw-inbox.js"
        if not sw_path.is_file():
            raise HTTPException(status_code=404, detail="sw-inbox.js не найден")
        return FileResponse(
            sw_path,
            media_type="application/javascript",
            headers={
                "Service-Worker-Allowed": "/",
                "Cache-Control": "no-cache",
            },
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        default_view_mode = os.getenv("CRM_VIEW_MODE") or "sheet"
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "request": request,
                "default_view_mode": default_view_mode,
                "asset_v": _compute_static_asset_version(),
            },
        )

    def _mask_account_payload_for_caller(request: Request, payload):
        if not (is_auth_enforced() and not has_valid_mcp_api_key(request)):
            return payload
        from app.accounts import mask_proxy_url
        from app.crm_auth import resolve_cached_request_user, resolve_request_crm_user

        caller = getattr(request.state, "crm_user", None)
        if caller is None:
            caller = resolve_cached_request_user(request.app.state.conn, request)
        if caller is None:
            with locked_conn(request.app.state.conn):
                caller = resolve_request_crm_user(request.app.state.conn, request)
        if caller is not None and caller.get("role") == "admin":
            return payload

        def _mask_item(item):
            if isinstance(item, dict) and "proxy_url" in item:
                return {**item, "proxy_url": mask_proxy_url(item.get("proxy_url"))}
            return item

        if isinstance(payload, list):
            return [_mask_item(item) for item in payload]
        if isinstance(payload, dict):
            out = _mask_item(payload)
            if isinstance(out.get("imported"), list):
                out = {**out, "imported": [_mask_item(item) for item in out["imported"]]}
            if isinstance(out.get("accounts"), list):
                out = {**out, "accounts": [_mask_item(item) for item in out["accounts"]]}
            return out
        return payload

    @app.post("/api/accounts/start")
    async def accounts_start(body: StartIn, request: Request):
        gateway = _gateway_for_provider(request, body.provider)
        fields = body.model_dump(exclude_unset=True)
        has_proxy = ("proxy_url" in fields) or ("proxy" in fields)
        proxy_url = body.proxy_url if body.proxy_url is not None else body.proxy
        access_scope = body.access_scope or body.access or "workspace"
        res = await _call_async(
            start_login,
            request.app.state.conn,
            body.phone,
            gateway,
            proxy_url=proxy_url,
            access_scope=access_scope,
            provider=body.provider,
            auth_mode=body.auth_mode,
            has_proxy=has_proxy,
        )
        return _mask_account_payload_for_caller(request, res)

    @app.post("/api/accounts/import-session")
    async def accounts_import_session(request: Request):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
        provider = str((payload if isinstance(payload, dict) else {}).get("provider") or "telegram").strip().lower()
        gw = _resolve_app_gateway(request.app, provider)
        imported = _call(
            import_session_accounts,
            request.app.state.conn,
            gw,
            payload,
        )
        for acc in imported:
            if isinstance(acc, dict) and acc.get("id") and acc.get("status") == "connected":
                await start_account_watch(request.app, int(acc["id"]))
        return _mask_account_payload_for_caller(
            request, {"imported": imported, "count": len(imported)}
        )

    @app.patch("/api/accounts/{account_id}/settings")
    async def accounts_settings_patch(
        account_id: int, body: AccountSettingsPatch, request: Request
    ):
        fields = body.model_dump(exclude_unset=True)
        updated = _call(
            update_account_settings,
            request.app.state.conn,
            account_id,
            proxy_url=body.proxy_url,
            access_scope=body.access_scope,
            daily_limit=body.daily_limit,
            has_proxy=("proxy_url" in fields),
        )
        with locked_conn(request.app.state.conn):
            row = request.app.state.conn.execute(
                "SELECT provider, session_path FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        if row and row["session_path"]:
            prov = str(row["provider"] or "telegram").strip().lower()
            if prov == "whatsapp":
                wa_gw = _resolve_app_gateway(request.app, "whatsapp")
                if wa_gw is not None and hasattr(wa_gw, "apply_proxy"):
                    try:
                        await wa_gw.apply_proxy(row["session_path"], updated.get("proxy_url"))
                    except GatewayError as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
            else:
                gw = getattr(request.app.state, "gateway", None)
                if gw is not None:
                    try:
                        if hasattr(gw, "apply_proxy"):
                            await gw.apply_proxy(row["session_path"], updated.get("proxy_url"))
                        elif hasattr(gw, "set_proxy"):
                            gw.set_proxy(row["session_path"], updated.get("proxy_url"))
                    except Exception:
                        pass
        return _mask_account_payload_for_caller(request, updated)

    @app.post("/api/accounts/{account_id}/code")
    async def accounts_code(account_id: int, body: CodeIn, request: Request):
        gateway = _gateway_for_account(request, account_id)
        result = await _call_async(
            confirm_login, request.app.state.conn, account_id, body.code, gateway
        )
        if result.get("status") == "connected":
            await start_account_watch(request.app, account_id)
        return _mask_account_payload_for_caller(request, result)

    @app.post("/api/accounts/{account_id}/password")
    async def accounts_password(account_id: int, body: PasswordIn, request: Request):
        gateway = _gateway_for_account(request, account_id)
        result = await _call_async(
            confirm_password, request.app.state.conn, account_id, body.password, gateway
        )
        if result.get("status") == "connected":
            await start_account_watch(request.app, account_id)
        return _mask_account_payload_for_caller(request, result)

    @app.get("/api/accounts")
    async def accounts_list(request: Request):
        items = await _call_ro_async(request.app.state.conn, list_accounts)
        return _mask_account_payload_for_caller(request, items)

    @app.get("/api/accounts/health-matrix")
    def accounts_health_matrix(request: Request, days: int = 7):
        try:
            tg_guards_mod = importlib.import_module("app.tg_outreach_guards")
        except ImportError:
            return _wave_c_module_unavailable(
                "app.tg_outreach_guards", "account pool health matrix"
            )
        matrix_fn = getattr(tg_guards_mod, "build_account_pool_health_matrix", None)
        if not callable(matrix_fn):
            return _wave_c_module_unavailable(
                "app.tg_outreach_guards", "build_account_pool_health_matrix"
            )
        eff_days = max(1, min(90, int(days)))
        return _call(matrix_fn, request.app.state.conn, days=eff_days)

    @app.get("/api/accounts/groups-inventory")
    async def accounts_groups_inventory(
        request: Request,
        account_ids: str = "",
        limit: int = 0,
        groups_only: bool = True,
    ):
        eff_limit = 0 if int(limit) <= 0 else max(1, min(int(limit), 5000))
        wanted_ids: set[int] = set()
        if str(account_ids or "").strip():
            for tok in str(account_ids).split(","):
                raw = tok.strip()
                if raw:
                    try:
                        wanted_ids.add(int(raw))
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=400, detail=f"Некорректный account_id: {raw}"
                        ) from exc

        with locked_conn(request.app.state.conn):
            rows = request.app.state.conn.execute(
                """
                SELECT id, telegram_username, session_path, status,
                       COALESCE(provider, 'telegram') AS provider
                FROM accounts
                WHERE status = 'connected'
                  AND COALESCE(provider, 'telegram') != 'whatsapp'
                ORDER BY id ASC
                """
            ).fetchall()
            candidates = [as_dict(r) for r in rows]

        if wanted_ids:
            candidates = [a for a in candidates if int(a["id"]) in wanted_ids]

        gateway = _gateway(request)
        accounts_scanned: list[dict[str, Any]] = []
        groups: list[dict[str, Any]] = []
        errors: dict[str, str] = {}

        for acc in candidates:
            acc_id = int(acc["id"])
            sess_path = str(acc.get("session_path") or "").strip()
            raw_uname = str(acc.get("telegram_username") or "").strip().lstrip("@")
            acc_uname = f"@{raw_uname}" if raw_uname else f"id={acc_id}"
            if not sess_path:
                errors[str(acc_id)] = "Пустой путь к сессии"
                continue
            try:
                acc_groups = await gateway.list_groups(sess_path, limit=eff_limit)
            except Exception as exc:
                errors[str(acc_id)] = str(exc) or exc.__class__.__name__
                continue
            filtered: list[dict[str, Any]] = []
            for item in acc_groups or []:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "")
                if groups_only and kind not in ("private_group", "public_group"):
                    continue
                row = dict(item)
                row["account_id"] = acc_id
                row["account_username"] = acc_uname
                filtered.append(row)
            accounts_scanned.append(
                {
                    "account_id": acc_id,
                    "account_username": acc_uname,
                    "count": len(filtered),
                }
            )
            groups.extend(filtered)

        groups.sort(
            key=lambda g: (
                -int(g.get("participants_count") or 0),
                str(g.get("title") or "").lower(),
            )
        )
        return {
            "ok": True,
            "accounts_scanned": accounts_scanned,
            "total": len(groups),
            "groups": groups,
            "errors": errors,
        }

    def _require_admin_write_rbac(request: Request) -> None:
        from app.crm_auth import resolve_request_crm_user

        if has_valid_mcp_api_key(request):
            return
        with locked_conn(request.app.state.conn):
            user = resolve_request_crm_user(request.app.state.conn, request)
        if user is not None:
            if user.get("role") != "admin":
                raise HTTPException(
                    status_code=403, detail="Доступ только для администратора"
                )
            return
        if is_auth_enforced():
            raise HTTPException(
                status_code=401, detail="Требуется авторизация CRM или MCP_API_KEY"
            )

    @app.post("/api/accounts/{account_id}/failover")
    def accounts_failover(account_id: int, request: Request):
        _require_admin_write_rbac(request)
        with locked_conn(request.app.state.conn):
            acc_row = request.app.state.conn.execute(
                "SELECT id FROM accounts WHERE id = ?",
                (int(account_id),),
            ).fetchone()
        if acc_row is None:
            raise HTTPException(status_code=404, detail="Аккаунт не найден")
        try:
            tg_guards_mod = importlib.import_module("app.tg_outreach_guards")
        except ImportError:
            return _wave_c_module_unavailable(
                "app.tg_outreach_guards", "failover_dead_account_pending"
            )
        failover_fn = getattr(tg_guards_mod, "failover_dead_account_pending", None)
        if not callable(failover_fn):
            return _wave_c_module_unavailable(
                "app.tg_outreach_guards", "failover_dead_account_pending"
            )
        return _call(failover_fn, request.app.state.conn, int(account_id))

    async def _cleanup_deleted_account_runtime(app, account_id: int, session_path: str | None) -> None:
        task = app.state.inbox_tasks.pop(account_id, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        app.state.inbox_synced.discard(account_id)
        if session_path:
            for gw in (getattr(app.state, "gateway", None), getattr(app.state, "wa_gateway", None)):
                if gw is not None and hasattr(gw, "_close"):
                    try:
                        await gw._close(session_path)
                    except Exception:
                        pass

    @app.delete("/api/accounts/{account_id}")
    async def accounts_delete(account_id: int, request: Request):
        with locked_conn(request.app.state.conn):
            row = request.app.state.conn.execute(
                "SELECT session_path, COALESCE(provider, 'telegram') AS provider FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
        pre_path = row["session_path"] if row else None
        provider = str((row["provider"] if row else "") or "telegram").strip().lower()
        target_gw = (
            _resolve_app_gateway(request.app, "whatsapp")
            if provider == "whatsapp"
            else request.app.state.gateway
        )
        await _cleanup_deleted_account_runtime(request.app, account_id, pre_path)
        if (
            provider == "whatsapp"
            and target_gw is not None
            and pre_path
            and hasattr(target_gw, "delete_session")
        ):
            try:
                await target_gw.delete_session(pre_path)
            except Exception:
                pass
        res = _call(
            delete_account,
            request.app.state.conn,
            account_id,
            target_gw,
        )
        return _mask_account_payload_for_caller(request, res)

    @app.post("/api/accounts/purge-dead")
    async def accounts_purge_dead(request: Request):
        from app.accounts import _is_spambot_restriction_error

        with locked_conn(request.app.state.conn):
            dead_rows = request.app.state.conn.execute(
                """
                SELECT id, session_path, health, last_error FROM accounts
                WHERE status != 'connected'
                   OR COALESCE(health, 'active') IN ('unauthorized', 'banned', 'frozen')
                """
            ).fetchall()
        for r in dead_rows:
            if (
                str(r["health"] or "").strip().lower() == "frozen"
                and _is_spambot_restriction_error(r["last_error"])
            ):
                continue
            await _cleanup_deleted_account_runtime(
                request.app, int(r["id"]), r["session_path"]
            )
        res = _call(
            purge_dead_accounts,
            request.app.state.conn,
            request.app.state.gateway,
            getattr(request.app.state, "wa_gateway", None),
        )
        return _mask_account_payload_for_caller(request, res)

    @app.post("/api/accounts/check-all")
    async def accounts_check_all(request: Request):
        res = await _call_async(
            check_all_accounts,
            request.app.state.conn,
            _resolve_app_gateway(request.app, "telegram"),
            _resolve_app_gateway(request.app, "whatsapp"),
        )
        return _mask_account_payload_for_caller(request, res)

    @app.patch("/api/accounts/{account_id}/limit")
    def accounts_limit_patch(account_id: int, body: AccountLimitPatch, request: Request):
        res = _call(
            set_daily_limit, request.app.state.conn, account_id, body.daily_limit
        )
        return _mask_account_payload_for_caller(request, res)

    @app.post("/api/accounts/{account_id}/reconnect")
    async def accounts_reconnect(account_id: int, request: Request):
        gateway = _gateway_for_account(request, account_id)
        result = await _call_async(
            reconnect_account, request.app.state.conn, account_id, gateway
        )
        if isinstance(result, dict) and result.get("status") == "connected":
            request.app.state.inbox_synced.discard(account_id)
            await start_account_watch(request.app, account_id)
        return _mask_account_payload_for_caller(request, result)

    def _list_all_folders(conn_obj):
        rows = conn_obj.execute(
            """
            SELECT f.*,
                   (SELECT COUNT(*) FROM leads l WHERE l.folder_id = f.id) AS leads_count
            FROM folders f
            ORDER BY f.account_id ASC, f.id ASC
            """
        ).fetchall()
        return [as_dict(r) for r in rows]

    @app.get("/api/folders")
    def folders_list(request: Request, account_id: int | None = None):
        if account_id is None or int(account_id) == 0:
            return _call(_list_all_folders, request.app.state.conn)
        return _call(list_folders, request.app.state.conn, int(account_id))

    @app.get("/api/accounts/{account_id}/folders")
    def account_folders_list(account_id: int, request: Request):
        return _call(list_folders, request.app.state.conn, account_id)

    @app.post("/api/folders/pull")
    async def folders_pull(body: FolderPullIn, request: Request):
        gateway = _gateway(request)
        return await _call_async(
            pull_folders, request.app.state.conn, body.account_id, gateway
        )

    @app.patch("/api/folders/{folder_id}")
    def folders_patch(folder_id: int, body: FolderPatch, request: Request):
        return _call(
            update_folder, request.app.state.conn, folder_id, body.sync_enabled
        )

    @app.post("/api/folders/{folder_id}/sync")
    async def folders_sync(folder_id: int, request: Request):
        gateway = _gateway(request)
        return await _call_async(
            sync_folder, request.app.state.conn, folder_id, gateway
        )

    class FolderSyncBatchIn(BaseModel):
        account_id: int
        folder_ids: list[int] | None = None

    @app.post("/api/folders/sync-all")
    async def folders_sync_all(body: FolderSyncBatchIn, request: Request):
        gateway = _gateway(request)
        return await _call_async(
            sync_all_folders,
            request.app.state.conn,
            body.account_id,
            gateway,
            body.folder_ids,
        )

    async def _search_account_dialogs_for_one(
        request: Request,
        acc_id: int,
        q: str,
        crm_only: bool,
    ) -> list[dict]:
        with locked_conn(request.app.state.conn):
            account = load_account(request.app.state.conn, acc_id)
        if account["status"] != "connected":
            raise HTTPException(status_code=400, detail="Аккаунт не подключён")
        gateway = _gateway_for_account(request, acc_id)
        try:
            found = await gateway.search_dialogs(account["session_path"], q, limit=30)
        except GatewayError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        with locked_conn(request.app.state.conn):
            eligible_found = []
            for item in (found or [])[:30]:
                if not isinstance(item, dict):
                    continue
                pid = (
                    item.get("telegram_user_id")
                    if item.get("telegram_user_id") is not None
                    else item.get("peer_id")
                )
                try:
                    pid_int = int(pid) if pid is not None else None
                except (TypeError, ValueError):
                    pid_int = None
                inelig, _ = is_ineligible_reply_notify_peer(
                    request.app.state.conn,
                    peer_id=pid_int,
                    username=item.get("username"),
                    phone=item.get("phone"),
                    account_id=acc_id,
                    is_bot=bool(item.get("is_bot")),
                )
                if inelig:
                    continue
                if crm_only and pid_int is not None and not _person_is_crm_relevant(
                    request.app.state.conn,
                    acc_id,
                    pid_int,
                    item.get("username"),
                    item.get("phone"),
                    is_bot=bool(item.get("is_bot")),
                ):
                    continue
                eligible_found.append(item)
            saved = remember_dialogs(request.app.state.conn, acc_id, eligible_found)
            sync_dialog_read_receipts(request.app.state.conn, acc_id, eligible_found)
            if crm_only:
                saved = _filter_crm_only_rows(request.app.state.conn, saved)
        return saved

    async def _search_dialogs_multi_or_single(
        request: Request,
        account_id: int,
        q: str = "",
        crm_only: bool = False,
    ) -> list[dict]:
        if int(account_id) != 0:
            try:
                return await _search_account_dialogs_for_one(
                    request, int(account_id), q, bool(crm_only)
                )
            except LookupError as exc:
                raise HTTPException(status_code=404, detail="Не найдено") from exc

        with locked_conn(request.app.state.conn):
            acc_rows = request.app.state.conn.execute(
                """
                SELECT id FROM accounts
                WHERE status = 'connected'
                  AND COALESCE(health, 'active') = 'active'
                  AND lower(COALESCE(provider, 'telegram')) = 'telegram'
                ORDER BY id ASC
                """
            ).fetchall()
            if not acc_rows:
                acc_rows = request.app.state.conn.execute(
                    """
                    SELECT id FROM accounts
                    WHERE status = 'connected'
                    ORDER BY id ASC
                    """
                ).fetchall()
        combined: list[dict] = []
        seen_keys: set[tuple] = set()
        for row in acc_rows:
            aid = int(row["id"])
            try:
                part = await _search_account_dialogs_for_one(
                    request, aid, q, bool(crm_only)
                )
            except HTTPException:
                continue
            except Exception:
                continue
            for item in part:
                did = item.get("id")
                k = ("id", int(did)) if did is not None else (
                    "peer",
                    int(item.get("account_id") or aid),
                    item.get("telegram_user_id"),
                )
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                combined.append(item)
        combined.sort(
            key=lambda d: (
                str(d.get("last_message_at") or ""),
                int(d.get("id") or 0),
            ),
            reverse=True,
        )
        return combined

    @app.get("/api/accounts/{account_id}/dialogs")
    async def account_dialogs(
        account_id: int,
        request: Request,
        q: str = "",
        crm_only: bool = False,
    ):
        return await _search_dialogs_multi_or_single(
            request, account_id, q=q, crm_only=bool(crm_only)
        )

    @app.get("/api/inbox/telegram-search")
    async def inbox_telegram_search(
        request: Request,
        account_id: int = 0,
        q: str = "",
        crm_only: bool = True,
    ):
        return await _search_dialogs_multi_or_single(
            request, account_id, q=q, crm_only=bool(crm_only)
        )

    @app.post("/api/leads")
    async def leads_create(body: LeadIn, request: Request):
        conn = request.app.state.conn
        if body.telegram_user_id is not None and body.account_id is not None:
            created = _call(
                add_lead_from_dialog,
                conn,
                body.account_id,
                body.telegram_user_id,
                body.username,
                body.name,
                phone=body.phone,
                provider=body.provider,
                amount=body.amount,
                currency=body.currency,
                status=body.status,
                note=body.note,
                next_step=body.next_step,
                description=body.description,
                email=body.email,
                url=body.url,
                company=body.company,
                niche=body.niche,
                offer_type=body.offer_type,
                offer_details=body.offer_details,
                monthly_value=body.monthly_value,
                lead_source=body.lead_source,
                next_follow_up=body.next_follow_up,
                last_contacted=body.last_contacted,
                airtable_record_id=body.airtable_record_id,
            )
        else:
            created = _call(
                create_lead,
                conn,
                account_id=body.account_id,
                telegram_user_id=body.telegram_user_id,
                username=body.username,
                name=body.name,
                phone=body.phone,
                status=body.status,
                note=body.note,
                next_step=body.next_step,
                description=body.description,
                email=body.email,
                url=body.url,
                provider=body.provider,
                amount=body.amount,
                currency=body.currency,
                company=body.company,
                niche=body.niche,
                offer_type=body.offer_type,
                offer_details=body.offer_details,
                monthly_value=body.monthly_value,
                lead_source=body.lead_source,
                next_follow_up=body.next_follow_up,
                last_contacted=body.last_contacted,
                airtable_record_id=body.airtable_record_id,
            )
        return created

    @app.get("/api/leads")
    async def leads_search(
        request: Request,
        q: str = "",
        status: str = "",
        folder_id: int | None = None,
        provider: str = "",
        segment: str = "",
        compact: int = 0,
        per_stage: int = 0,
    ):
        conn = request.app.state.conn
        is_compact = int(compact or 0) == 1
        eff_per_stage = max(0, min(int(per_stage or 0), 500))
        db_file = _resolve_db_file_path_fast(conn)
        can_cache = (
            is_compact
            and bool(db_file)
            and os.path.isfile(str(db_file))
            and not _conn_has_uncommitted_tx(conn)
        )
        cache_key = (q, status or "", folder_id, provider or "", segment, eff_per_stage)
        db_seq = 0
        if can_cache:
            leads_cache = getattr(request.app.state, "_leads_compact_cache", None)
            if not isinstance(leads_cache, dict):
                leads_cache = {}
                request.app.state._leads_compact_cache = leads_cache
            db_seq = int(getattr(request.app.state, "_db_write_seq", 0))
            entry = leads_cache.get(cache_key)
            now_mono = time.monotonic()
            if entry is not None:
                c_at, c_seq, c_wm, c_bytes = entry
                if c_seq == db_seq and (now_mono - c_at) < 45.0:
                    cur_wm = await _call_ro_async(conn, _leads_logical_watermark)
                    if (
                        cur_wm == c_wm
                        and int(getattr(request.app.state, "_db_write_seq", 0)) == db_seq
                    ):
                        return Response(content=c_bytes, media_type="application/json")
            inflight = getattr(request.app.state, "_leads_inflight", None)
            if not isinstance(inflight, dict):
                inflight = {}
                request.app.state._leads_inflight = inflight
            flight_key = (cache_key, db_seq)
            cur_loop = asyncio.get_running_loop()
            task = inflight.get(flight_key)
            if task is None or task.done() or task.get_loop() is not cur_loop:
                async def _build_leads_cached():
                    try:
                        wm_built, raw_b = await _call_ro_async(
                            conn,
                            _search_leads_enriched_json_bytes_with_watermark,
                            q,
                            status or None,
                            folder_id,
                            provider or None,
                            segment,
                            compact,
                            eff_per_stage,
                        )
                        if (
                            wm_built is not None
                            and not _conn_has_uncommitted_tx(conn)
                            and int(getattr(request.app.state, "_db_write_seq", 0)) == db_seq
                        ):
                            if len(leads_cache) >= 16:
                                leads_cache.clear()
                            leads_cache[cache_key] = (
                                time.monotonic(),
                                db_seq,
                                wm_built,
                                raw_b,
                            )
                        return raw_b
                    finally:
                        if inflight.get(flight_key) is asyncio.current_task():
                            inflight.pop(flight_key, None)

                task = asyncio.create_task(_build_leads_cached())
                inflight[flight_key] = task
            raw_bytes = await asyncio.shield(task)
            return Response(content=raw_bytes, media_type="application/json")
        raw_bytes = await _call_ro_async(
            conn,
            _search_leads_enriched_json_bytes,
            q,
            status or None,
            folder_id,
            provider or None,
            segment,
            compact,
            eff_per_stage,
        )
        return Response(content=raw_bytes, media_type="application/json")

    @app.get("/api/queues/manual-social")
    def queues_manual_social_get(
        request: Request,
        language: str = "",
        q: str = "",
        limit: int = 200,
    ):
        items = _call(
            _list_manual_queue_leads,
            request.app.state.conn,
            segment="social_manual",
            language=language or None,
            q=q,
            limit=limit,
        )
        return {
            "ok": True,
            "segment": "social_manual",
            "total": len(items),
            "count": len(items),
            "items": items,
            "leads": items,
        }

    @app.get("/api/queues/assisted-jobs")
    def queues_assisted_jobs_get(
        request: Request,
        language: str = "",
        q: str = "",
        limit: int = 200,
    ):
        items = _call(
            _list_manual_queue_leads,
            request.app.state.conn,
            segment="vacancy_assisted",
            language=language or None,
            q=q,
            limit=limit,
        )
        return {
            "ok": True,
            "segment": "vacancy_assisted",
            "total": len(items),
            "count": len(items),
            "items": items,
            "leads": items,
        }

    class LeadBulkIn(BaseModel):
        lead_ids: list[int]
        action: str
        status: str | None = None
        folder_id: int | str | None = None
        amount: int | float | str | None = None
        currency: str | None = None
        campaign_id: int | None = None
        value: str | int | float | None = None

    class LeadMergeIn(BaseModel):
        source_lead_id: int
        target_lead_id: int

    @app.post("/api/leads/bulk")
    def leads_bulk(body: LeadBulkIn, request: Request):
        from app.leads import bulk_leads_action

        return _call(
            bulk_leads_action,
            request.app.state.conn,
            body.lead_ids,
            body.action,
            status=body.status,
            folder_id=body.folder_id,
            amount=body.amount,
            currency=body.currency,
            campaign_id=body.campaign_id,
            value=body.value,
        )

    @app.get("/api/leads/duplicates")
    def leads_duplicates(request: Request):
        from app.leads import find_duplicate_leads

        return _call(find_duplicate_leads, request.app.state.conn)

    @app.post("/api/leads/merge")
    def leads_merge(body: LeadMergeIn, request: Request):
        from app.leads import merge_leads

        return _call(
            merge_leads,
            request.app.state.conn,
            body.source_lead_id,
            body.target_lead_id,
        )

    @app.get("/api/leads/export.csv")
    def leads_export_csv(
        request: Request,
        q: str = "",
        status: str = "",
        folder_id: int | None = None,
        provider: str = "",
    ):
        from fastapi.responses import Response
        from app.leads import export_leads_csv

        csv_text = _call(
            export_leads_csv,
            request.app.state.conn,
            q=q,
            status=status or None,
            folder_id=folder_id,
            provider=provider or None,
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="leads_export.csv"'
            },
        )

    class SnippetIn(BaseModel):
        shortcut: str
        title: str
        body: str

    @app.get("/api/snippets")
    def snippets_list(request: Request):
        return _call(list_snippets, request.app.state.conn)

    @app.post("/api/snippets")
    def snippets_create(body: SnippetIn, request: Request):
        return _call(
            create_snippet,
            request.app.state.conn,
            body.shortcut,
            body.title,
            body.body,
        )

    @app.delete("/api/snippets/{snippet_id}")
    def snippets_delete(snippet_id: int, request: Request):
        return _call(delete_snippet, request.app.state.conn, snippet_id)

    @app.get("/api/leads/{lead_id}")
    async def leads_get(lead_id: int, request: Request):
        lead = _call(get_lead, request.app.state.conn, lead_id)
        if isinstance(lead, dict):
            _normalize_lead_v2_fields(lead)
        return lead

    @app.get("/api/leads/{lead_id}/card")
    async def leads_card(lead_id: int, request: Request):
        card = _call(lead_card, request.app.state.conn, lead_id)
        if isinstance(card, dict):
            _normalize_lead_v2_fields(card)
        return card

    @app.post("/api/leads/{lead_id}/mark-manual-sent")
    def lead_mark_manual_sent(
        lead_id: int, request: Request, body: MarkManualSentIn | None = None
    ):
        updated = _call(
            _mark_manual_sent_tx,
            request.app.state.conn,
            lead_id,
            requested_status=body.status if body is not None else None,
            note=body.note if body is not None else None,
            last_contacted=body.last_contacted if body is not None else None,
        )
        return updated

    async def _resolve_and_enrich_client_profile(
        request: Request,
        *,
        lead_id: int | None = None,
        dialog_id: int | None = None,
        refresh: bool = False,
    ) -> dict:
        conn = request.app.state.conn
        try:
            profile = await _run_db_sync(
                conn,
                get_client_full_profile,
                conn,
                lead_id=lead_id,
                dialog_id=dialog_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Не найдено") from exc
        tg_prof = profile.get("telegram_profile") or {}
        need_live = bool(refresh) or tg_prof.get("source") == "crm_only"

        dialogs_pool = profile.get("dialogs") or []
        gateway = _resolve_app_gateway(request.app, "telegram")
        did_backfill = False
        primary_did = profile.get("primary_dialog_id")
        primary_dlg = (
            next(
                (
                    d
                    for d in dialogs_pool
                    if d.get("id") is not None and int(d["id"]) == int(primary_did)
                ),
                None,
            )
            if primary_did is not None
            else None
        )
        if (
            primary_dlg is not None
            and gateway is not None
            and hasattr(gateway, "fetch_messages")
            and str(primary_dlg.get("provider") or "telegram").strip().lower() == "telegram"
            and str(primary_dlg.get("account_status") or "").strip().lower() == "connected"
            and not _is_dead_account_health(primary_dlg.get("account_health"))
            and not (
                isinstance(gateway, (type(None), TelethonGateway))
                and str(primary_dlg.get("account_session_path") or "").startswith("data/sessions/demo")
            )
        ):
            msg_cnt = int(primary_dlg.get("msg_count") or 0)
            last_at_norm = _norm_ts(primary_dlg.get("last_message_at"))
            has_snap = bool(
                str(primary_dlg.get("last_message_preview") or "").strip() or last_at_norm
            )

            def _load_primary_max_msg_at(c) -> str:
                mr = c.execute(
                    "SELECT MAX(REPLACE(COALESCE(sent_at, ''), ' ', 'T')) AS max_at FROM messages WHERE dialog_id = ?",
                    (int(primary_did),),
                ).fetchone()
                return _norm_ts(mr["max_at"]) if mr is not None else ""

            max_msg_norm = await _run_db_sync(conn, _load_primary_max_msg_at, conn)
            if (msg_cnt == 0 and has_snap) or (
                bool(last_at_norm) and last_at_norm > max_msg_norm
            ):
                try:
                    await get_thread(conn, int(primary_did), gateway, 50)
                    did_backfill = True
                except Exception:
                    did_backfill = False

        if not need_live:
            if did_backfill:
                return await _run_db_sync(
                    conn,
                    get_client_full_profile,
                    conn,
                    lead_id=lead_id,
                    dialog_id=dialog_id,
                )
            return profile

        candidate_acc_ids: list[int] = []
        if tg_prof.get("account_id") is not None:
            candidate_acc_ids.append(int(tg_prof["account_id"]))
        for d in dialogs_pool:
            if d.get("account_id") is not None and int(d["account_id"]) not in candidate_acc_ids:
                candidate_acc_ids.append(int(d["account_id"]))
        if profile.get("lead") and profile["lead"].get("account_id") is not None:
            laid = int(profile["lead"]["account_id"])
            if laid not in candidate_acc_ids:
                candidate_acc_ids.append(laid)

        peer_target = tg_prof.get("peer_id") or tg_prof.get("username")
        if not peer_target:
            if did_backfill:
                return await _run_db_sync(
                    conn,
                    get_client_full_profile,
                    conn,
                    lead_id=lead_id,
                    dialog_id=dialog_id,
                )
            return profile

        def _pick_tg_account(pref_ids: list[int]) -> dict | None:
            checked = list(pref_ids)
            for ar in conn.execute(
                "SELECT id FROM accounts WHERE status = 'connected' ORDER BY id ASC"
            ).fetchall():
                aid_val = int(ar[0])
                if aid_val not in checked:
                    checked.append(aid_val)
            for aid in checked:
                try:
                    acc = load_account(conn, aid)
                except LookupError:
                    continue
                prov = str(acc.get("provider") or "telegram").strip().lower()
                if prov != "telegram" or acc.get("status") != "connected":
                    continue
                if str(acc.get("health") or "active").strip().lower() in ("unauthorized", "banned"):
                    continue
                sess_path = str(acc.get("session_path") or "")
                if sess_path.startswith("data/sessions/demo") and isinstance(
                    getattr(request.app.state, "gateway", None), (type(None), TelethonGateway)
                ):
                    continue
                return acc
            return None

        chosen_acc = await _run_db_sync(conn, _pick_tg_account, candidate_acc_ids)
        fetch_fn = getattr(gateway, "fetch_peer_profile", None) if gateway is not None else None
        if chosen_acc is None or not callable(fetch_fn):
            if did_backfill:
                return await _run_db_sync(
                    conn,
                    get_client_full_profile,
                    conn,
                    lead_id=lead_id,
                    dialog_id=dialog_id,
                )
            return profile

        try:
            fetched = await fetch_fn(
                chosen_acc["session_path"],
                tg_prof.get("peer_id") or tg_prof.get("username"),
                username=tg_prof.get("username"),
            )
        except Exception:
            fetched = None

        if isinstance(fetched, dict):
            stored_peer = fetched.get("peer_id") or tg_prof.get("peer_id")
            if stored_peer is not None:
                await _run_db_sync(
                    conn,
                    upsert_peer_profile,
                    conn,
                    int(chosen_acc["id"]),
                    int(stored_peer),
                    fetched,
                )
            refreshed = await _run_db_sync(
                conn,
                get_client_full_profile,
                conn,
                lead_id=lead_id,
                dialog_id=dialog_id,
            )
            r_tg = refreshed.get("telegram_profile")
            if isinstance(r_tg, dict):
                if r_tg.get("source") == "crm_only":
                    for k in (
                        "bio",
                        "status_text",
                        "is_premium",
                        "is_verified",
                        "is_scam",
                        "is_fake",
                        "common_chats_count",
                        "personal_channel",
                    ):
                        if fetched.get(k) is not None and not r_tg.get(k):
                            r_tg[k] = fetched[k]
                r_tg["source"] = "telegram_live"
            return refreshed
        if did_backfill:
            return await _run_db_sync(
                conn,
                get_client_full_profile,
                conn,
                lead_id=lead_id,
                dialog_id=dialog_id,
            )
        return profile

    @app.get("/api/leads/{lead_id}/profile")
    async def leads_profile(lead_id: int, request: Request, refresh: bool = False):
        return await _resolve_and_enrich_client_profile(
            request, lead_id=lead_id, refresh=bool(refresh)
        )

    @app.get("/api/dialogs/{dialog_id}/profile")
    async def dialogs_profile(dialog_id: int, request: Request, refresh: bool = False):
        return await _resolve_and_enrich_client_profile(
            request, dialog_id=dialog_id, refresh=bool(refresh)
        )

    @app.get("/api/leads/{lead_id}/events")
    async def leads_events_list(lead_id: int, request: Request, limit: int = 200):
        from app.events import list_lead_events

        _call(get_lead, request.app.state.conn, lead_id)
        return _call(list_lead_events, request.app.state.conn, lead_id, limit=limit)

    @app.post("/api/leads/{lead_id}/notes")
    def lead_note_create(lead_id: int, body: NoteIn, request: Request):
        return _call(add_note, request.app.state.conn, lead_id, body.body)

    @app.post("/api/leads/{lead_id}/tasks")
    def lead_task_create(lead_id: int, body: TaskIn, request: Request):
        return _call(create_task, request.app.state.conn, lead_id, body.title)

    @app.post("/api/tasks/{task_id}/done")
    def task_done(task_id: int, body: TaskDoneIn, request: Request):
        return _call(set_task_done, request.app.state.conn, task_id, body.done)

    @app.get("/api/property-defs")
    def property_def_list(request: Request, object_type: str | None = None):
        return _call(list_property_defs, request.app.state.conn, object_type)

    @app.post("/api/property-defs")
    def property_def_create(body: PropertyDefIn, request: Request):
        return _call(
            create_property_def,
            request.app.state.conn,
            name=body.name,
            type_=body.type,
            object_type=body.object_type,
        )

    @app.delete("/api/property-defs/{prop_id}")
    def property_def_delete(prop_id: int, request: Request):
        return _call(delete_property_def, request.app.state.conn, prop_id)

    @app.put("/api/leads/{lead_id}/properties/{property_id}")
    def lead_property_set(
        lead_id: int, property_id: int, body: PropertyValueIn, request: Request
    ):
        return _call(
            set_lead_property,
            request.app.state.conn,
            lead_id,
            property_id,
            body.value,
        )

    @app.patch("/api/leads/{lead_id}")
    async def leads_patch(lead_id: int, body: LeadPatch, request: Request):
        fields = body.model_dump(exclude_unset=True)
        v7_keys = (
            "video_status",
            "videos_sent_at",
            "who_is_summary",
            "snooze_until",
            "snooze_cancel_on_reply",
        )
        v7_fields = {k: fields.pop(k) for k in v7_keys if k in fields}
        updated = _call(update_lead, request.app.state.conn, lead_id, **fields)
        if v7_fields:
            def _apply_v7_lead_fields(conn_obj):
                _ensure_v7_schema(conn_obj)
                now = utc_now()
                if (
                    v7_fields.get("video_status") == "videos_sent"
                    and "videos_sent_at" not in v7_fields
                ):
                    v7_fields["videos_sent_at"] = now
                if "snooze_cancel_on_reply" in v7_fields and v7_fields["snooze_cancel_on_reply"] is not None:
                    v7_fields["snooze_cancel_on_reply"] = 1 if bool(v7_fields["snooze_cancel_on_reply"]) else 0
                assigns = ", ".join(f"{k} = ?" for k in v7_fields)
                vals = [*v7_fields.values(), now, int(lead_id)]
                conn_obj.execute(
                    f"UPDATE leads SET {assigns}, updated_at = ? WHERE id = ?",
                    vals,
                )
                conn_obj.commit()
                return get_lead(conn_obj, int(lead_id))

            updated = _call(_apply_v7_lead_fields, request.app.state.conn)
            if isinstance(updated, dict):
                _normalize_lead_v2_fields(updated)
        return updated

    @app.post("/api/leads/{lead_id}/enrich")
    def leads_enrich(lead_id: int, request: Request):
        res = _call(enrich_lead_profile, request.app.state.conn, lead_id)
        return {"ok": True, **res}

    @app.post("/api/leads/{lead_id}/macro/videos")
    @app.post("/api/leads/{lead_id}/macros/videos-sent")
    @app.post("/api/leads/{lead_id}/video-macro")
    def leads_video_macro(lead_id: int, request: Request, body: VideoMacroIn | None = None):
        hours = body.snooze_hours if body is not None else 24
        res = _call(
            execute_video_macro,
            request.app.state.conn,
            lead_id,
            snooze_hours=hours,
        )
        return {"ok": True, **res}

    @app.get("/api/pipeline/stages")
    async def pipeline_stages_list(request: Request):
        return await _call_ro_async(request.app.state.conn, list_pipeline_stages)

    @app.post("/api/pipeline/stages")
    def pipeline_stages_create(body: PipelineStageIn, request: Request):
        return _call(
            create_pipeline_stage,
            request.app.state.conn,
            key=body.key,
            label=body.label,
            position=body.position,
            color=body.color,
        )

    @app.patch("/api/pipeline/stages/{stage_key}")
    def pipeline_stages_patch(
        stage_key: str, body: PipelineStagePatch, request: Request
    ):
        return _call(
            update_pipeline_stage,
            request.app.state.conn,
            stage_key,
            label=body.label,
            position=body.position,
            color=body.color,
        )

    @app.post("/api/reminders")
    def reminders_create(body: ReminderIn, request: Request):
        return _call(
            create_reminder,
            request.app.state.conn,
            body.lead_id,
            body.due_at,
            body.text,
        )

    @app.get("/api/reminders")
    def reminders_list(request: Request, scope: str = "open"):
        return _call(list_reminders, request.app.state.conn, scope)

    @app.post("/api/reminders/{reminder_id}/done")
    def reminders_done(reminder_id: int, request: Request):
        return _call(complete_reminder, request.app.state.conn, reminder_id)

    @app.post("/api/reminders/{reminder_id}/postpone")
    def reminders_postpone(reminder_id: int, body: PostponeIn, request: Request):
        return _call(
            postpone_reminder, request.app.state.conn, reminder_id, body.due_at
        )

    @app.get("/api/focus/today")
    async def focus_today(
        request: Request,
        stale_days: int = 3,
        now: str | None = None,
    ):
        raw_bytes = await _call_ro_async(
            request.app.state.conn,
            _get_today_focus_json_bytes,
            now=now,
            stale_days=stale_days,
        )
        return Response(content=raw_bytes, media_type="application/json")

    @app.post("/api/digest/send")
    def digest_send(request: Request):
        opener = getattr(request.app.state, "digest_opener", None)
        return _call(send_morning_digest, request.app.state.conn, opener=opener)

    @app.post("/api/digest/outreach-report")
    def digest_outreach_report_send(
        request: Request,
        body: OutreachReportSendIn | None = None,
        period: str | None = None,
    ):
        if body is not None and body.period is not None:
            eff_period = body.period
        elif period is not None:
            eff_period = period
        else:
            eff_period = "7d"
        eff_title = body.title if body is not None else None
        opener = getattr(request.app.state, "digest_opener", None)
        return _call(
            send_outreach_period_report,
            request.app.state.conn,
            period=eff_period,
            opener=opener,
            title=eff_title,
        )

    @app.post("/api/digest/callback")
    def digest_callback(body: DigestCallbackIn, request: Request):
        return _call(apply_digest_callback, request.app.state.conn, body.data)

    @app.post("/api/digest/webhook")
    @app.post("/api/bot/webhook")
    async def digest_webhook(request: Request):
        if not has_valid_bot_webhook_secret(request):
            raise HTTPException(status_code=401, detail="Неверный секрет webhook")
        try:
            update = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Неизвестное действие") from exc
        if isinstance(update, dict) and not update.get("callback_query"):
            if isinstance(update.get("message"), dict):
                opener = getattr(request.app.state, "digest_opener", None) or getattr(request.app.state, "bot_opener", None)
                gateway = getattr(request.app.state, "gateway", None)
                if gateway is None:
                    with locked_conn(request.app.state.conn):
                        tg_id, tg_hash = _resolve_tg_creds(request.app.state.conn)
                    if tg_id and tg_hash:
                        gateway = _resolve_app_gateway(request.app, "telegram")
                res = await _call_async(
                    handle_bot_reply_to_lead,
                    request.app.state.conn,
                    update,
                    gateway=gateway,
                    wa_gateway=_resolve_app_gateway(request.app, "whatsapp"),
                    opener=opener,
                )
                if isinstance(res, dict) and res.get("replied"):
                    return res
                msg_obj = update["message"]
                msg_text = str(msg_obj.get("text") or "").strip()
                if msg_text.startswith("/start"):
                    chat_obj = msg_obj.get("chat") or {}
                    from_obj = msg_obj.get("from") or {}
                    _runtime_logger.info(
                        "Bot /start received: chat_id=%s username=%s",
                        chat_obj.get("id"),
                        from_obj.get("username") or "",
                    )
                return {
                    "ok": True,
                    "replied": False,
                    "ignored": True,
                    "reason": str((res or {}).get("reason") or "ignored"),
                }
            if isinstance(update.get("edited_message"), dict):
                return {
                    "ok": True,
                    "replied": False,
                    "ignored": True,
                    "reason": "edited_message",
                }
        data = _call(callback_data_from_update, update)
        cb_q = update.get("callback_query") if isinstance(update, dict) else None
        chat_id = None
        cb_id = None
        if isinstance(cb_q, dict):
            if cb_q.get("id") is not None:
                cb_id = str(cb_q["id"])
            msg = cb_q.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("chat"), dict) and msg["chat"].get("id") is not None:
                chat_id = str(msg["chat"]["id"])
            elif isinstance(cb_q.get("from"), dict) and cb_q["from"].get("id") is not None:
                chat_id = str(cb_q["from"]["id"])
        if data.startswith("send_draft:"):
            _, _, raw_draft_id = data.partition(":")
            try:
                draft_id_int = int(raw_draft_id.strip())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Некорректный draft_id") from exc
            opener = getattr(request.app.state, "digest_opener", None) or getattr(request.app.state, "bot_opener", None)
            gateway = getattr(request.app.state, "gateway", None)
            if gateway is None:
                with locked_conn(request.app.state.conn):
                    tg_id, tg_hash = _resolve_tg_creds(request.app.state.conn)
                if tg_id and tg_hash:
                    gateway = _resolve_app_gateway(request.app, "telegram")
            return await _call_async(
                handle_send_draft_callback,
                request.app.state.conn,
                draft_id_int,
                chat_id=chat_id,
                callback_query_id=cb_id,
                gateway=gateway,
                wa_gateway=_resolve_app_gateway(request.app, "whatsapp"),
                opener=opener,
            )
        cb_res = _call(
            apply_digest_callback,
            request.app.state.conn,
            data,
            chat_id=chat_id,
            require_chat_auth=True,
        )
        if isinstance(cb_res, dict) and cb_res.get("error") == "unauthorized_chat":
            if cb_id:
                opener = getattr(request.app.state, "digest_opener", None) or getattr(
                    request.app.state, "bot_opener", None
                )
                with locked_conn(request.app.state.conn):
                    bot_tok, _ = resolve_colleague_bot_credentials(request.app.state.conn)
                _answer_callback_safe(bot_tok, cb_id, "Нет доступа к чату", opener)
            raise HTTPException(status_code=403, detail="Нет доступа к чату")
        if isinstance(cb_res, dict) and cb_id:
            cb_act = cb_res.get("action")
            cb_toast = None
            if cb_act == "unqualified":
                cb_toast = "Переведён в Неквал — алерты отключены"
            elif cb_act == "unqualified_skipped_won":
                cb_toast = "Сделка уже выиграна — не переводим в Неквал"
            elif cb_act == "unqualified_skipped_ineligible":
                cb_toast = "Сервисный/бот-чат пропущен"
            if cb_toast:
                opener = getattr(request.app.state, "digest_opener", None) or getattr(
                    request.app.state, "bot_opener", None
                )
                with locked_conn(request.app.state.conn):
                    bot_tok, _ = resolve_colleague_bot_credentials(request.app.state.conn)
                _answer_callback_safe(bot_tok, cb_id, cb_toast, opener)
        return cb_res

    @app.get("/api/operator")
    def operator_get(request: Request):
        return _call(operator_status, request.app.state.conn)

    @app.post("/api/operator/bot-login")
    def operator_bot_login(request: Request):
        opener = getattr(request.app.state, "bot_opener", None)
        return _call(poll_bot_login, request.app.state.conn, opener)

    @app.post("/api/operator/update")
    async def operator_update(request: Request):
        try:
            update = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Не апдейт") from exc
        return _call(apply_bot_update, request.app.state.conn, update)

    @app.get("/api/inbox")
    async def inbox_list(
        request: Request,
        account_id: int | None = None,
        q: str = "",
        chip: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        with_counts: bool = False,
        crm_only: bool = False,
        group_by_lead: bool = False,
        limit: int | None = None,
        segment: str = "",
        queue: str | None = None,
        folder_id: int | None = None,
        compact: int = 0,
    ):
        if account_id is None or account_id == 0:
            rows = await _call_ro_async(
                request.app.state.conn,
                lambda c: c.execute(
                    "SELECT id FROM accounts WHERE status = 'connected'"
                ).fetchall(),
            )
            for r in rows:
                await ensure_private_inbox(request.app, int(r["id"]))
        else:
            await ensure_private_inbox(request.app, account_id)
        seg_filter = _parse_segment_filter(segment)
        fetch_limit = 2000 if (seg_filter or queue or folder_id is not None) else None
        raw_bytes = await _call_ro_async(
            request.app.state.conn,
            _fetch_inbox_and_enrich_json_bytes,
            unified=bool(group_by_lead),
            account_id=account_id,
            q=q,
            chip=chip,
            provider=provider,
            status=status,
            with_counts=bool(with_counts),
            crm_only=bool(crm_only),
            fetch_limit=fetch_limit,
            seg_filter=seg_filter,
            out_limit=limit,
            queue=queue,
            folder_id=folder_id,
            compact=compact,
        )
        return Response(content=raw_bytes, media_type="application/json")

    @app.get("/api/inbox/unified")
    async def inbox_unified_list(
        request: Request,
        account_id: int | None = None,
        q: str = "",
        chip: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        crm_only: bool = True,
        limit: int | None = None,
        segment: str = "",
        queue: str | None = None,
        folder_id: int | None = None,
        compact: int = 0,
    ):
        if account_id is None or account_id == 0:
            rows = await _call_ro_async(
                request.app.state.conn,
                lambda c: c.execute(
                    "SELECT id FROM accounts WHERE status = 'connected'"
                ).fetchall(),
            )
            for r in rows:
                await ensure_private_inbox(request.app, int(r["id"]))
        else:
            await ensure_private_inbox(request.app, account_id)
        seg_filter = _parse_segment_filter(segment)
        fetch_limit = 2000 if (seg_filter or queue or folder_id is not None) else limit
        raw_bytes = await _call_ro_async(
            request.app.state.conn,
            _fetch_inbox_and_enrich_json_bytes,
            unified=True,
            account_id=account_id,
            q=q,
            chip=chip,
            provider=provider,
            status=status,
            with_counts=True,
            crm_only=bool(crm_only),
            fetch_limit=fetch_limit,
            seg_filter=seg_filter,
            out_limit=limit,
            queue=queue,
            folder_id=folder_id,
            compact=compact,
        )
        return Response(content=raw_bytes, media_type="application/json")

    @app.get("/api/inbox/counts")
    async def inbox_counts_get(
        request: Request,
        account_id: int | None = None,
        q: str = "",
        provider: str | None = None,
        status: str | None = None,
        crm_only: bool = False,
    ):
        conn = request.app.state.conn
        db_file = _resolve_db_file_path_fast(conn)
        can_cache = (
            bool(db_file)
            and os.path.isfile(str(db_file))
            and not _conn_has_uncommitted_tx(conn)
        )
        cache_key = (account_id, q or "", provider or "", status or "", bool(crm_only))
        if can_cache:
            cnt_cache = getattr(request.app.state, "_inbox_counts_cache", None)
            if not isinstance(cnt_cache, dict):
                cnt_cache = {}
                request.app.state._inbox_counts_cache = cnt_cache
            db_seq = int(getattr(request.app.state, "_db_write_seq", 0))
            entry = cnt_cache.get(cache_key)
            now_mono = time.monotonic()
            if entry is not None:
                c_at, c_seq, c_wm, c_bytes = entry
                if c_seq == db_seq and (now_mono - c_at) < 30.0:
                    cur_wm = await _call_ro_async(conn, _leads_logical_watermark)
                    if (
                        cur_wm == c_wm
                        and int(getattr(request.app.state, "_db_write_seq", 0)) == db_seq
                    ):
                        return Response(content=c_bytes, media_type="application/json")
            inflight = getattr(request.app.state, "_inbox_counts_inflight", None)
            if not isinstance(inflight, dict):
                inflight = {}
                request.app.state._inbox_counts_inflight = inflight
            flight_key = (cache_key, db_seq)
            cur_loop = asyncio.get_running_loop()
            task = inflight.get(flight_key)
            if task is None or task.done() or task.get_loop() is not cur_loop:
                async def _build_inbox_counts_cached():
                    try:
                        wm_built, raw_b = await _call_ro_async(
                            conn,
                            _fetch_inbox_counts_bundle_json_bytes_with_watermark,
                            account_id,
                            q,
                            provider,
                            status,
                            bool(crm_only),
                        )
                        if (
                            wm_built is not None
                            and not _conn_has_uncommitted_tx(conn)
                            and int(getattr(request.app.state, "_db_write_seq", 0)) == db_seq
                        ):
                            if len(cnt_cache) >= 32:
                                cnt_cache.clear()
                            cnt_cache[cache_key] = (
                                time.monotonic(),
                                db_seq,
                                wm_built,
                                raw_b,
                            )
                        return raw_b
                    finally:
                        if inflight.get(flight_key) is asyncio.current_task():
                            inflight.pop(flight_key, None)

                task = asyncio.create_task(_build_inbox_counts_cached())
                inflight[flight_key] = task
            raw_bytes = await asyncio.shield(task)
            return Response(content=raw_bytes, media_type="application/json")
        return await _call_ro_async(
            conn,
            _fetch_inbox_counts_bundle,
            account_id,
            q,
            provider,
            status,
            bool(crm_only),
        )

    @app.post("/api/inbox/dialogs/{dialog_id}/unread")
    @app.post("/api/dialogs/{dialog_id}/unread")
    def inbox_dialog_mark_unread(
        dialog_id: int, request: Request, crm_only: bool = False
    ):
        conn = request.app.state.conn
        out = _call(mark_dialog_unread, conn, dialog_id)
        if isinstance(out, dict):
            aid = out.get("account_id")
            if crm_only:
                with locked_conn(conn):
                    out = {
                        **out,
                        "counts": get_inbox_counts(conn, aid, crm_only=True),
                        "all_counts": get_inbox_counts(conn, None, crm_only=True),
                    }
            if aid is not None:
                request.app.state.inbox_hub.publish(int(aid), out)
        return out

    def _mark_dialog_read_tx(conn, dialog_id: int, crm_only: bool) -> tuple[dict, int | None]:
        row_max = conn.execute(
            "SELECT MAX(telegram_message_id) FROM messages WHERE dialog_id = ? AND direction = 'in'",
            (int(dialog_id),),
        ).fetchone()
        max_in_id = int(row_max[0]) if row_max and row_max[0] is not None else None

        can_fast_crm = (
            crm_only
            and mark_dialog_read is getattr(_inbox_mod, "mark_dialog_read", None)
            and hasattr(_inbox_mod, "ensure_dialog_notify_columns")
            and hasattr(_inbox_mod, "_advance_dialog_read_state")
            and hasattr(_inbox_mod, "_load_dialog_public")
            and hasattr(_inbox_mod, "_query_inbox_rows")
            and hasattr(_inbox_mod, "compute_inbox_counts")
        )
        if can_fast_crm:
            _inbox_mod.ensure_dialog_notify_columns(conn)
            existing = conn.execute("SELECT * FROM dialogs WHERE id = ?", (int(dialog_id),)).fetchone()
            if existing is None:
                raise LookupError("dialog")
            _inbox_mod._advance_dialog_read_state(
                conn, existing, utc_now(), max_id=None, force_bump_turn=True
            )
            conn.commit()
            out = _inbox_mod._load_dialog_public(conn, int(dialog_id))
            all_crm = _inbox_mod._query_inbox_rows(conn, crm_only=True)
            aid_val = int(out["account_id"])
            out["counts"] = _inbox_mod.compute_inbox_counts(
                [r for r in all_crm if int(r.get("account_id") or 0) == aid_val]
            )
            out["all_counts"] = _inbox_mod.compute_inbox_counts(all_crm)
            return out, max_in_id

        out = mark_dialog_read(conn, dialog_id)
        if isinstance(out, dict) and crm_only:
            aid_val = out.get("account_id")
            if hasattr(_inbox_mod, "_query_inbox_rows") and hasattr(_inbox_mod, "compute_inbox_counts"):
                all_crm = _inbox_mod._query_inbox_rows(conn, crm_only=True)
                counts = _inbox_mod.compute_inbox_counts(
                    [r for r in all_crm if aid_val is None or int(r.get("account_id") or 0) == int(aid_val)]
                )
                all_counts = _inbox_mod.compute_inbox_counts(all_crm)
            else:
                counts = get_inbox_counts(conn, aid_val, crm_only=True)
                all_counts = get_inbox_counts(conn, None, crm_only=True)
            out = {**out, "counts": counts, "all_counts": all_counts}
        return out, max_in_id

    @app.post("/api/inbox/dialogs/{dialog_id}/read")
    @app.post("/api/dialogs/{dialog_id}/read")
    async def inbox_dialog_mark_read(
        dialog_id: int, request: Request, crm_only: bool = False
    ):
        conn = request.app.state.conn
        out, max_in_id = _call(_mark_dialog_read_tx, conn, dialog_id, bool(crm_only))
        if not isinstance(out, dict):
            return out
        aid = out.get("account_id")
        if aid is not None:
            request.app.state.inbox_hub.publish(int(aid), out)
        peer_id = (
            out.get("peer_id")
            if out.get("peer_id") is not None
            else out.get("telegram_user_id")
        )
        if aid is not None and peer_id is not None:
            try:
                with locked_conn(conn):
                    acc = load_account(conn, int(aid))
            except LookupError:
                acc = None
            if isinstance(acc, dict) and acc.get("status") == "connected":
                sess_path = str(acc.get("session_path") or "")
                is_demo = sess_path.startswith("data/sessions/demo")
                app_gw = getattr(request.app.state, "gateway", None)
                if not (
                    is_demo and isinstance(app_gw, (type(None), TelethonGateway))
                ):
                    provider = str(acc.get("provider") or "telegram").strip().lower()
                    gw = _resolve_app_gateway(request.app, provider)
                    if gw is not None and hasattr(gw, "mark_dialog_read"):
                        try:
                            params = inspect.signature(gw.mark_dialog_read).parameters
                            accepts_var_kw = any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in params.values()
                            )
                            if accepts_var_kw or "max_id" in params:
                                res = gw.mark_dialog_read(
                                    sess_path, int(peer_id), max_id=max_in_id
                                )
                            else:
                                res = gw.mark_dialog_read(sess_path, int(peer_id))
                            if inspect.isawaitable(res):
                                await asyncio.wait_for(res, timeout=3.0)
                        except Exception:
                            pass
        return out

    @app.get("/api/inbox/events")
    async def inbox_events(request: Request, account_id: int = 0, crm_only: bool = False):
        conn = request.app.state.conn
        if account_id != 0:
            await _call_ro_async(conn, _check_account_exists_ro, account_id)
            await ensure_private_inbox(request.app, account_id)
        else:
            rows = await _call_ro_async(
                conn,
                lambda c: c.execute(
                    "SELECT id FROM accounts WHERE status = 'connected'"
                ).fetchall(),
            )
            for r in rows:
                await ensure_private_inbox(request.app, int(r["id"]))

        async def gen():
            hub = request.app.state.inbox_hub
            queue = hub.subscribe(account_id)
            try:
                yield _sse("live", {"ok": _watch_alive(request.app, account_id)})
                snap = await _call_ro_async(
                    conn,
                    list_inbox,
                    account_id,
                    "",
                    None,
                    None,
                    None,
                    False,
                    crm_only=bool(crm_only),
                )
                yield _sse("snapshot", snap)
                yield _sse(
                    "meta",
                    {
                        "workspace_total_dialogs": getattr(
                            snap, "workspace_total_dialogs", len(snap)
                        )
                    },
                )
                while not hub.is_closed:
                    try:
                        dialog = await asyncio.wait_for(queue.get(), timeout=15)
                    except asyncio.TimeoutError:
                        if hub.is_closed or await request.is_disconnected():
                            break
                        yield _sse("live", {"ok": _watch_alive(request.app, account_id)})
                        yield ": ping\n\n"
                        continue
                    if hub.is_closed or (
                        isinstance(dialog, dict) and dialog.get("__sse_shutdown__")
                    ):
                        break
                    if isinstance(dialog, dict) and "__sse_event__" in dialog:
                        yield _sse(
                            str(dialog.get("__sse_event__") or "message"),
                            dialog.get("payload") or {},
                        )
                        continue
                    if crm_only and isinstance(dialog, dict):
                        allowed = await _call_ro_async(
                            conn, _filter_crm_only_rows, [dialog]
                        )
                        if not allowed:
                            continue
                    yield _sse("dialog", dialog)
            finally:
                hub.unsubscribe(account_id, queue)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/dialogs/open-by-lead")
    def dialogs_open_by_lead(body: OpenByLeadIn, request: Request):
        return _call(
            open_dialog_by_lead,
            request.app.state.conn,
            body.lead_id,
            body.account_id,
            telegram_user_id=body.telegram_user_id,
            username=body.username,
            phone=body.phone,
            name=body.name,
        )

    @app.post("/api/dialogs/start-direct")
    async def dialogs_start_direct(body: StartDirectDialogIn, request: Request):
        conn = request.app.state.conn
        gateway = None
        if body.account_id:
            try:
                with locked_conn(conn):
                    acc = load_account(conn, body.account_id)
                prov = str(acc.get("provider") or "telegram").strip().lower()
                if not str(acc.get("session_path") or "").startswith("data/sessions/demo"):
                    gateway = _resolve_app_gateway(request.app, prov)
            except Exception:
                gateway = None
        else:
            gateway = _resolve_app_gateway(request.app, "telegram")
        return await _call_async(
            start_direct_dialog,
            conn,
            body.handle,
            body.account_id,
            body.name,
            gateway=gateway,
        )

    @app.post("/api/dialogs/switch-account")
    async def dialogs_switch_account(body: SwitchAccountIn, request: Request):
        conn = request.app.state.conn
        target_account_id = int(body.target_account_id)

        def _resolve_or_find_existing(db_conn) -> dict:
            acc_row = db_conn.execute(
                "SELECT * FROM accounts WHERE id = ?",
                (target_account_id,),
            ).fetchone()
            if acc_row is None:
                raise LookupError("account")
            target_acc = as_dict(acc_row)

            lead_id = int(body.lead_id) if body.lead_id is not None else None
            peer_id = int(body.peer_id) if body.peer_id is not None else None
            username = (body.username or "").strip().lstrip("@") or None
            phone: str | None = None
            name: str | None = None

            if body.dialog_id is not None:
                src_row = db_conn.execute(
                    "SELECT * FROM dialogs WHERE id = ?",
                    (int(body.dialog_id),),
                ).fetchone()
                if (
                    src_row is None
                    and lead_id is None
                    and peer_id is None
                    and not username
                ):
                    raise LookupError("dialog")
                if src_row is not None:
                    src = as_dict(src_row)
                    if lead_id is None and src.get("lead_id") is not None:
                        lead_id = int(src["lead_id"])
                    if peer_id is None and src.get("peer_id") is not None:
                        peer_id = int(src["peer_id"])
                    if not username and src.get("username"):
                        username = (
                            str(src["username"]).strip().lstrip("@") or None
                        )
                    if not phone and src.get("phone"):
                        phone = str(src["phone"]).strip() or None
                    if not name and src.get("title"):
                        name = str(src["title"]).strip() or None

            if lead_id is not None:
                lrow = db_conn.execute(
                    "SELECT * FROM leads WHERE id = ?",
                    (lead_id,),
                ).fetchone()
                if lrow is not None:
                    ld = as_dict(lrow)
                    if peer_id is None and ld.get("telegram_user_id") is not None:
                        peer_id = int(ld["telegram_user_id"])
                    if not username and ld.get("username"):
                        username = (
                            str(ld["username"]).strip().lstrip("@") or None
                        )
                    if not phone and ld.get("phone"):
                        phone = str(ld["phone"]).strip() or None
                    if not name and ld.get("name"):
                        name = str(ld["name"]).strip() or None

            lookup_uname = clean_tg_username_lookup(username) or None
            if lead_id is None and (peer_id is not None or lookup_uname):
                d_uname_l = sql_norm_tg_username_expr("username")
                l_clauses = []
                l_params: list = []
                if peer_id is not None and not (
                    900000 <= int(peer_id) < 1000000
                ):
                    l_clauses.append("telegram_user_id = ?")
                    l_params.append(int(peer_id))
                if lookup_uname:
                    l_clauses.append(f"(username IS NOT NULL AND {d_uname_l} = ?)")
                    l_params.append(lookup_uname)
                if l_clauses:
                    lrow2 = db_conn.execute(
                        f"SELECT * FROM leads WHERE {' OR '.join(l_clauses)} ORDER BY id ASC LIMIT 1",
                        l_params,
                    ).fetchone()
                    if lrow2 is not None:
                        ld2 = as_dict(lrow2)
                        lead_id = int(ld2["id"])
                        if peer_id is None and ld2.get("telegram_user_id") is not None:
                            peer_id = int(ld2["telegram_user_id"])
                        if not phone and ld2.get("phone"):
                            phone = str(ld2["phone"]).strip() or None
                        if not name and ld2.get("name"):
                            name = str(ld2["name"]).strip() or None

            d_uname_expr = sql_norm_tg_username_expr("d.username")
            existing = db_conn.execute(
                f"""
                SELECT d.id
                FROM dialogs d
                WHERE d.account_id = ?
                  AND d.peer_type = 'user'
                  AND COALESCE(d.is_group, 0) = 0
                  AND (
                      (? IS NOT NULL AND d.lead_id = ?)
                      OR (? IS NOT NULL AND d.peer_id = ?)
                      OR (? IS NOT NULL AND d.username IS NOT NULL AND {d_uname_expr} = ?)
                      OR (? IS NOT NULL AND d.phone IS NOT NULL AND d.phone = ?)
                  )
                ORDER BY (CASE WHEN ? IS NOT NULL AND d.lead_id = ? THEN 0 ELSE 1 END),
                         d.last_message_at DESC,
                         d.id DESC
                LIMIT 1
                """,
                (
                    target_account_id,
                    lead_id,
                    lead_id,
                    peer_id,
                    peer_id,
                    lookup_uname,
                    lookup_uname,
                    phone,
                    phone,
                    lead_id,
                    lead_id,
                ),
            ).fetchone()

            if existing is not None:
                dlg_id = int(existing["id"])
                if lead_id is not None:
                    db_conn.execute(
                        "UPDATE dialogs SET lead_id = COALESCE(lead_id, ?) WHERE id = ?",
                        (lead_id, dlg_id),
                    )
                    db_conn.commit()
                dlg_dict = _load_dialog_public(db_conn, dlg_id)
                dlg_dict.setdefault(
                    "account_health", target_acc.get("health") or "active"
                )
                return {
                    "created": False,
                    "dialog": dlg_dict,
                    "target_acc": target_acc,
                }

            if lead_id is not None:
                dlg_dict = open_dialog_by_lead(
                    db_conn,
                    lead_id=lead_id,
                    account_id=target_account_id,
                    telegram_user_id=peer_id,
                    username=username,
                    phone=phone,
                    name=name,
                )
                dlg_dict.setdefault(
                    "account_health", target_acc.get("health") or "active"
                )
                return {
                    "created": True,
                    "dialog": dlg_dict,
                    "target_acc": target_acc,
                }

            if peer_id is not None and not (900000 <= int(peer_id) < 1000000):
                dlg_dict = open_dialog_by_lead(
                    db_conn,
                    lead_id=None,
                    account_id=target_account_id,
                    telegram_user_id=peer_id,
                    username=username,
                    phone=phone,
                    name=name,
                )
                dlg_dict.setdefault(
                    "account_health", target_acc.get("health") or "active"
                )
                return {
                    "created": True,
                    "dialog": dlg_dict,
                    "target_acc": target_acc,
                }

            handle = (
                f"@{username.lstrip('@')}" if username else (phone or None)
            )
            if not handle:
                raise ValueError(
                    "Укажите dialog_id, lead_id, peer_id или username"
                )

            pre_existing_ids = [
                int(r[0])
                for r in db_conn.execute(
                    "SELECT id FROM dialogs WHERE account_id = ?",
                    (target_account_id,),
                ).fetchall()
            ]
            return {
                "created": None,
                "handle": handle,
                "name": name,
                "target_acc": target_acc,
                "pre_existing_ids": pre_existing_ids,
            }

        resolved = _call(_resolve_or_find_existing, conn)
        target_acc = resolved["target_acc"]
        prov = str(target_acc.get("provider") or "telegram").strip().lower()
        sess_path = str(target_acc.get("session_path") or "")
        is_demo = sess_path.startswith("data/sessions/demo")
        gw = None
        if not (
            is_demo
            and isinstance(
                getattr(request.app.state, "gateway", None),
                (type(None), TelethonGateway),
            )
        ):
            try:
                gw = _resolve_app_gateway(request.app, prov)
            except Exception as exc:
                _runtime_logger.warning(
                    "switch-account gateway resolve failed: %s", exc
                )
                gw = None

        if resolved["created"] is None:
            direct_res = await _call_async(
                start_direct_dialog,
                conn,
                resolved["handle"],
                target_account_id,
                resolved["name"],
                gateway=gw,
            )
            dlg_dict = direct_res["dialog"]
            dlg_dict.setdefault(
                "account_health", target_acc.get("health") or "active"
            )
            created = int(dlg_dict["id"]) not in set(
                resolved.get("pre_existing_ids") or []
            )
        else:
            dlg_dict = resolved["dialog"]
            created = bool(resolved["created"])

        dlg_id = int(dlg_dict["id"])
        health_norm = str(target_acc.get("health") or "active").strip().lower()
        peer_val = dlg_dict.get("telegram_user_id")
        is_synth = peer_val is not None and (
            900000 <= int(peer_val) < 1000000
        )

        if (
            gw is not None
            and target_acc.get("status") == "connected"
            and health_norm not in ("unauthorized", "banned")
            and not (is_demo and isinstance(gw, TelethonGateway))
            and not is_synth
        ):
            try:
                messages = await get_thread(conn, dlg_id, gw, 50)
            except Exception as exc:
                _runtime_logger.warning(
                    "switch-account get_thread fallback for dialog %s: %s",
                    dlg_id,
                    exc,
                )
                messages = _call(list_messages, conn, dlg_id, 50)
        else:
            messages = _call(list_messages, conn, dlg_id, 50)

        return {
            "ok": True,
            "dialog": dlg_dict,
            "messages": messages,
            "created": bool(created),
        }

    @app.post("/api/inbox/sync")
    async def inbox_sync_now(request: Request, body: InboxSyncIn | None = None):
        conn = request.app.state.conn
        target_id = body.account_id if body is not None else None
        crm_only = bool(body.crm_only) if body is not None else False
        if target_id is None or int(target_id) == 0:
            with locked_conn(conn):
                rows = conn.execute(
                    "SELECT id FROM accounts WHERE status = 'connected'"
                ).fetchall()
            for r in rows:
                aid = int(r["id"])
                request.app.state.inbox_synced.discard(aid)
                await ensure_private_inbox(request.app, aid)
                await start_account_watch(request.app, aid)
            await sync_crm_dialog_messages_backfill_once(
                request.app, account_id=None, max_dialogs=80
            )
            with locked_conn(conn):
                repair_dialog_last_from_peer_drift(conn, account_id=None)
                dialogs = list_inbox(conn, 0, "", crm_only=crm_only)
            return {"synced": len(rows), "dialogs": dialogs}
        aid = int(target_id)
        request.app.state.inbox_synced.discard(aid)
        await ensure_private_inbox(request.app, aid)
        await start_account_watch(request.app, aid)
        await sync_crm_dialog_messages_backfill_once(
            request.app, account_id=aid, max_dialogs=80
        )
        with locked_conn(conn):
            repair_dialog_last_from_peer_drift(conn, account_id=aid)
            dialogs = list_inbox(conn, aid, "", crm_only=crm_only)
        return {"synced": 1, "dialogs": dialogs}

    @app.post("/api/settings/tg-credentials")
    def settings_set_tg_credentials(body: TgCredentialsIn, request: Request):
        api_id = str(body.api_id or "").strip()
        api_hash = str(body.api_hash or "").strip()
        if not api_id.isdigit() or not api_hash:
            raise HTTPException(status_code=400, detail="Укажите числовой api_id и строку api_hash")
        now = utc_now()
        conn = request.app.state.conn
        with locked_conn(conn):
            conn.execute(
                """
                INSERT INTO kv_settings (key, value, updated_at) VALUES ('tg_api_id', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (api_id, now),
            )
            conn.execute(
                """
                INSERT INTO kv_settings (key, value, updated_at) VALUES ('tg_api_hash', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (api_hash, now),
            )
            conn.commit()
        os.environ["TG_API_ID"] = api_id
        os.environ["TG_API_HASH"] = api_hash
        return {"ok": True, "api_id": int(api_id)}

    @app.get("/api/dialogs/{dialog_id}/messages")
    async def dialog_messages(
        dialog_id: int,
        request: Request,
        before_id: int | None = None,
        limit: int = 50,
        q: str | None = None,
        fast: int = 0,
    ):
        conn = request.app.state.conn
        cap = max(1, min(int(limit or 50), 200))
        if before_id is not None or (q and str(q).strip()):
            return await _call_ro_async(
                conn, list_messages, dialog_id, cap, before_id=before_id, q=q
            )
        demo_row, (tg_id, tg_hash) = await _call_ro_async(
            conn,
            lambda c: (
                c.execute(
                    """
                    SELECT d.peer_type, d.is_group, a.status, a.session_path, a.provider, a.id AS account_id
                    FROM dialogs d
                    JOIN accounts a ON a.id = d.account_id
                    WHERE d.id = ?
                    """,
                    (dialog_id,),
                ).fetchone(),
                _resolve_tg_creds(c),
            ),
        )
        has_tg_creds = bool(tg_id and tg_hash)
        is_demo_or_offline = bool(
            demo_row
            and (
                str(demo_row["session_path"] or "").startswith("data/sessions/demo")
                or (
                    str(demo_row["provider"] or "telegram").strip().lower() != "whatsapp"
                    and request.app.state.gateway is None
                    and (not has_tg_creds or os.environ.get("DISABLE_TG_WATCHES") == "1")
                )
            )
            and demo_row["status"] == "connected"
            and demo_row["peer_type"] == "user"
            and not int(demo_row["is_group"] or 0)
        )
        if is_demo_or_offline:
            return await _call_ro_async(conn, list_messages, dialog_id, cap)
        if int(fast or 0) == 1:
            cached = await _call_ro_async(conn, list_messages, dialog_id, cap)
            if cached:
                refresh_at = getattr(request.app.state, "_thread_bg_refresh_at", None)
                if refresh_at is None:
                    refresh_at = {}
                    request.app.state._thread_bg_refresh_at = refresh_at
                inflight = getattr(
                    request.app.state, "_thread_bg_refresh_inflight", None
                )
                if inflight is None:
                    inflight = set()
                    request.app.state._thread_bg_refresh_inflight = inflight
                bg_tasks = getattr(
                    request.app.state, "_thread_bg_refresh_tasks", None
                )
                if bg_tasks is None:
                    bg_tasks = set()
                    request.app.state._thread_bg_refresh_tasks = bg_tasks

                now_mono = time.monotonic()
                last_ts = refresh_at.get(dialog_id)
                cooldown_ok = last_ts is None or (now_mono - float(last_ts)) >= 60.0
                is_live_user_dialog = bool(
                    demo_row
                    and demo_row["status"] == "connected"
                    and demo_row["peer_type"] == "user"
                    and not int(demo_row["is_group"] or 0)
                    and not str(demo_row["session_path"] or "").startswith(
                        "data/sessions/demo"
                    )
                )
                if dialog_id not in inflight and cooldown_ok and is_live_user_dialog:
                    provider = str(demo_row["provider"] or "telegram").strip().lower()
                    bg_gateway = None
                    try:
                        bg_gateway = (
                            _gateway_for_provider(request, "whatsapp")
                            if provider == "whatsapp"
                            else _gateway(request)
                        )
                    except HTTPException:
                        bg_gateway = None
                    if bg_gateway is not None:
                        prev_count = len(cached)
                        prev_max_tg = max(
                            (int(m.get("telegram_message_id") or 0) for m in cached),
                            default=0,
                        )
                        with locked_conn(conn):
                            dlg_state = conn.execute(
                                "SELECT * FROM dialogs WHERE id = ?",
                                (dialog_id,),
                            ).fetchone()
                        prev_outbox_max = (
                            int(as_dict(dlg_state).get("read_outbox_max_id") or 0)
                            if dlg_state is not None
                            else 0
                        )
                        account_id = int(demo_row["account_id"])
                        inflight.add(dialog_id)
                        refresh_at[dialog_id] = now_mono

                        async def _bg_refresh_thread():
                            try:
                                refreshed = await get_thread(
                                    conn, dialog_id, bg_gateway, cap
                                )
                                refresh_at[dialog_id] = time.monotonic()
                                new_count = (
                                    len(refreshed) if isinstance(refreshed, list) else 0
                                )
                                new_max_tg = (
                                    max(
                                        (
                                            int(m.get("telegram_message_id") or 0)
                                            for m in refreshed
                                        ),
                                        default=0,
                                    )
                                    if isinstance(refreshed, list)
                                    else 0
                                )
                                with locked_conn(conn):
                                    cur_dlg = conn.execute(
                                        "SELECT * FROM dialogs WHERE id = ?",
                                        (dialog_id,),
                                    ).fetchone()
                                    cur_outbox_max = (
                                        int(
                                            as_dict(cur_dlg).get("read_outbox_max_id")
                                            or 0
                                        )
                                        if cur_dlg is not None
                                        else 0
                                    )
                                    changed = (
                                        new_count != prev_count
                                        or new_max_tg != prev_max_tg
                                        or cur_outbox_max != prev_outbox_max
                                    )
                                    updated_dlg = (
                                        _load_dialog_public(conn, dialog_id)
                                        if changed
                                        else None
                                    )
                                if isinstance(updated_dlg, dict):
                                    request.app.state.inbox_hub.publish(
                                        account_id, updated_dlg
                                    )
                            except Exception:
                                pass
                            finally:
                                inflight.discard(dialog_id)

                        task = asyncio.create_task(_bg_refresh_thread())
                        bg_tasks.add(task)
                        task.add_done_callback(bg_tasks.discard)
                return cached
        if demo_row and str(demo_row["provider"] or "telegram").strip().lower() == "whatsapp":
            gateway = _gateway_for_provider(request, "whatsapp")
            return await _call_async(get_thread, conn, dialog_id, gateway, cap)
        gateway = _gateway(request)
        return await _call_async(
            get_thread, conn, dialog_id, gateway, cap
        )

    def _resolve_dialog_gateway(dialog_id: int, request: Request):
        conn = request.app.state.conn
        with locked_conn(conn):
            demo_row = conn.execute(
                """
                SELECT a.session_path, a.provider
                FROM dialogs d
                JOIN accounts a ON a.id = d.account_id
                WHERE d.id = ?
                """,
                (dialog_id,),
            ).fetchone()
        if demo_row and str(demo_row["provider"] or "telegram").strip().lower() == "whatsapp":
            return _gateway_for_provider(request, "whatsapp")
        if (
            demo_row
            and request.app.state.gateway is None
            and str(demo_row["session_path"] or "").startswith("data/sessions/demo")
        ):
            return None
        return _gateway(request)

    @app.post("/api/dialogs/{dialog_id}/messages")
    async def dialog_send(dialog_id: int, body: MessageIn, request: Request):
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        reply_target = body.reply_to if body.reply_to is not None else body.reply_to_msg_id
        return await _call_async(
            send_reply,
            conn,
            dialog_id,
            body.text,
            gateway,
            reply_target,
            schedule_date=body.schedule_date,
        )

    @app.post("/api/dialogs/{dialog_id}/ai-draft")
    async def dialog_ai_draft(dialog_id: int, request: Request):
        raw_body = await request.body()
        mode = "draft"
        if raw_body.strip():
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="Ожидается объект JSON")
            parsed_in = AiDraftIn(**payload)
            mode = str(parsed_in.mode or "draft").strip().lower() or "draft"
        if mode not in _VALID_AI_DRAFT_MODES:
            raise HTTPException(
                status_code=400,
                detail=f"Неподдерживаемый mode '{mode}'. Ожидается: {', '.join(sorted(_VALID_AI_DRAFT_MODES))}",
            )
        conn = request.app.state.conn
        with locked_conn(conn):
            dlg_exists = conn.execute(
                "SELECT id FROM dialogs WHERE id = ?", (int(dialog_id),)
            ).fetchone()
        if dlg_exists is None:
            raise HTTPException(status_code=404, detail="Диалог не найден")
        try:
            ai_inbox_mod = importlib.import_module("app.ai_inbox")
        except ImportError:
            return _wave_c_module_unavailable(
                "app.ai_inbox", "generate_grounded_reply_draft"
            )
        async_draft_fn = getattr(ai_inbox_mod, "generate_grounded_reply_draft_async", None)
        if callable(async_draft_fn):
            return await _call_async(async_draft_fn, conn, int(dialog_id), mode=mode)
        draft_fn = getattr(ai_inbox_mod, "generate_grounded_reply_draft", None)
        if not callable(draft_fn):
            return _wave_c_module_unavailable(
                "app.ai_inbox", "generate_grounded_reply_draft"
            )
        return _call(draft_fn, conn, int(dialog_id), mode=mode)

    @app.get("/api/bot-drafts/{draft_id}")
    def bot_draft_get(draft_id: int, request: Request):
        with locked_conn(request.app.state.conn):
            row = get_bot_reply_draft(request.app.state.conn, int(draft_id))
        if row is None:
            raise HTTPException(status_code=404, detail="Черновик не найден")
        return row

    @app.get("/api/dialogs/{dialog_id}/bot-drafts")
    def dialog_bot_drafts_list(dialog_id: int, request: Request, limit: int = 10):
        safe_limit = max(1, min(50, int(limit or 10)))
        with locked_conn(request.app.state.conn):
            return list_bot_reply_drafts(
                request.app.state.conn, int(dialog_id), limit=safe_limit
            )

    @app.post("/api/dialogs/{dialog_id}/send-snooze")
    async def dialog_send_snooze(dialog_id: int, body: SendSnoozeIn, request: Request):
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        reply_target = body.reply_to if body.reply_to is not None else body.reply_to_msg_id
        raw_hours = body.snooze_hours if body.snooze_hours is not None else body.snoozeHours
        snooze_hours = 48 if raw_hours is None else int(raw_hours)
        if snooze_hours < 0 or snooze_hours > 24 * 90:
            raise HTTPException(
                status_code=400, detail="snooze_hours должен быть от 0 до 2160"
            )
        sent_res = await _call_async(
            send_reply,
            conn,
            dialog_id,
            body.text,
            gateway,
            reply_target,
        )
        snooze_meta = _call(_apply_dialog_lead_snooze, conn, int(dialog_id), snooze_hours)
        if isinstance(sent_res, dict):
            return {
                **sent_res,
                "ok": True,
                "message": sent_res,
                **snooze_meta,
            }
        return {"ok": True, "message": sent_res, **snooze_meta}

    @app.patch("/api/dialogs/{dialog_id}/messages/{telegram_message_id}")
    async def dialog_edit_message(
        dialog_id: int,
        telegram_message_id: int,
        body: MessageEditIn,
        request: Request,
    ):
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        return await _call_async(
            edit_dialog_message,
            conn,
            dialog_id,
            telegram_message_id,
            body.text,
            gateway,
        )

    @app.post("/api/dialogs/{dialog_id}/media")
    @app.post("/api/dialogs/{dialog_id}/media/upload")
    async def dialog_send_media(dialog_id: int, request: Request):
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        content_type = (request.headers.get("content-type") or "").lower()

        if "multipart/form-data" in content_type:
            raw_ct = request.headers.get("content-type") or ""
            try:
                from starlette.formparsers import MultiPartException as _StarletteMultiPartException
            except ImportError:
                class _StarletteMultiPartException(Exception):  # type: ignore[no-redef]
                    pass

            form = None
            has_multipart_pkg = (
                importlib.util.find_spec("python_multipart") is not None
                or importlib.util.find_spec("multipart") is not None
            )
            if has_multipart_pkg:
                try:
                    form = await request.form()
                except _StarletteMultiPartException as exc:
                    raise HTTPException(
                        status_code=400, detail="Некорректный multipart-файл"
                    ) from exc
                except (AssertionError, RuntimeError):
                    form = None

            if form is not None:
                try:
                    upload = form.get("file")
                    if upload is None or not hasattr(upload, "read"):
                        raise HTTPException(status_code=400, detail="Файл не передан")
                    file_bytes = await upload.read()
                    filename = str(getattr(upload, "filename", None) or form.get("filename") or "upload.bin")
                    mime_type = str(getattr(upload, "content_type", None) or form.get("mime_type") or "")
                    media_type = str(form.get("media_type") or "document")
                    caption = str(form.get("caption") or "")
                    raw_reply = form.get("reply_to") if form.get("reply_to") is not None else form.get("reply_to_msg_id")
                    raw_dur = form.get("duration")
                    schedule_date = str(form.get("schedule_date") or "").strip() or None
                finally:
                    try:
                        await form.close()
                    except Exception:
                        pass
            else:
                raw_body = await request.body()
                fields_map, files_map = _parse_multipart_payload(raw_ct, raw_body)
                file_tuple = files_map.get("file") or (next(iter(files_map.values())) if files_map else None)
                if file_tuple is None:
                    raise HTTPException(status_code=400, detail="Файл не передан")
                orig_fname, part_mime, file_bytes = file_tuple
                filename = str(orig_fname or fields_map.get("filename") or "upload.bin")
                mime_type = str(part_mime or fields_map.get("mime_type") or "")
                media_type = str(fields_map.get("media_type") or "document")
                caption = str(fields_map.get("caption") or "")
                raw_reply = fields_map.get("reply_to") if fields_map.get("reply_to") is not None else fields_map.get("reply_to_msg_id")
                raw_dur = fields_map.get("duration")
                schedule_date = str(fields_map.get("schedule_date") or "").strip() or None

            reply_target = int(raw_reply) if raw_reply not in (None, "", "null") else None
            try:
                duration = int(round(float(raw_dur))) if raw_dur not in (None, "", "null") else None
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="Некорректная длительность") from exc
        else:
            try:
                raw_json = await request.json()
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
            try:
                body = MediaSendIn.model_validate(raw_json)
            except Exception as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            raw_b64 = (body.data_base64 or "").strip()
            if "," in raw_b64 and raw_b64.startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            try:
                file_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Некорректный base64 файл") from exc
            filename = body.filename
            mime_type = body.mime_type
            media_type = body.media_type
            caption = body.caption
            duration = body.duration
            reply_target = body.reply_to if body.reply_to is not None else body.reply_to_msg_id
            schedule_date = body.schedule_date

        return await _call_async(
            send_dialog_media,
            conn,
            dialog_id,
            file_bytes,
            filename,
            mime_type=mime_type,
            media_type=media_type,
            caption=caption,
            duration=duration,
            reply_to=reply_target,
            gateway=gateway,
            schedule_date=schedule_date,
        )

    @app.get("/media/inbox/{filename}")
    def serve_inbox_media_file(filename: str, request: Request):
        safe_name = Path(filename).name
        target = INBOX_MEDIA_DIR / safe_name
        if not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail="Медиафайл не найден")
        range_header = request.headers.get("range")
        playable_flag = str(request.query_params.get("playable") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if playable_flag:
            cache_stem = Path(safe_name).stem
            wav_bytes = ensure_playable_voice_wav(
                target.read_bytes(),
                cache_key=cache_stem,
            )
            if wav_bytes:
                cached_wav = INBOX_MEDIA_DIR / "playable" / f"{cache_stem}.wav"
                wav_target = cached_wav if cached_wav.is_file() else target
                if wav_target.is_file() and wav_target == cached_wav:
                    resp = build_range_response(wav_target, range_header, media_type="audio/wav")
                    resp.headers["Cache-Control"] = "no-store"
                    return resp
                return Response(
                    content=wav_bytes,
                    media_type="audio/wav",
                    headers={"Accept-Ranges": "bytes", "Cache-Control": "no-store"},
                )
        guessed_mime, _ = mimetypes.guess_type(target.name)
        return build_range_response(
            target,
            range_header,
            media_type=guessed_mime or "application/octet-stream",
            csp="sandbox",
        )

    @app.get("/api/dialogs/{dialog_id}/avatar")
    async def dialog_avatar_get(dialog_id: int, request: Request):
        conn = request.app.state.conn
        if not _conn_has_uncommitted_tx(conn):
            cached = await _call_ro_async(conn, _try_read_cached_avatar_ro, dialog_id)
            if cached is not None:
                data, mime, cache_control = cached
                return Response(
                    content=data,
                    media_type=mime,
                    headers={"Cache-Control": cache_control},
                )
        try:
            gateway = _resolve_dialog_gateway(dialog_id, request)
        except Exception:
            gateway = None
        data, mime, cache_control = await _call_async(
            get_dialog_avatar_with_cache,
            conn,
            dialog_id,
            gateway=gateway,
        )
        return Response(
            content=data,
            media_type=mime,
            headers={"Cache-Control": cache_control},
        )

    @app.get("/api/dialogs/{dialog_id}/messages/{telegram_message_id}/media")
    async def dialog_get_message_media(
        dialog_id: int,
        telegram_message_id: int,
        request: Request,
    ):
        conn = request.app.state.conn
        with locked_conn(conn):
            msg_row = conn.execute(
                """
                SELECT m.*, d.peer_id, d.account_id, a.session_path
                FROM messages m
                JOIN dialogs d ON d.id = m.dialog_id
                JOIN accounts a ON a.id = d.account_id
                WHERE m.dialog_id = ? AND m.telegram_message_id = ?
                LIMIT 1
                """,
                (dialog_id, telegram_message_id),
            ).fetchone()
            if msg_row is None:
                msg_row = conn.execute(
                    """
                    SELECT m.*, d.peer_id, d.account_id, a.session_path
                    FROM messages m
                    JOIN dialogs d ON d.id = m.dialog_id
                    JOIN accounts a ON a.id = d.account_id
                    WHERE m.dialog_id = ? AND m.id = ?
                    LIMIT 1
                    """,
                    (dialog_id, telegram_message_id),
                ).fetchone()
        if msg_row is None:
            raise HTTPException(status_code=404, detail="Сообщение не найдено")

        range_header = request.headers.get("range")
        playable_flag = str(request.query_params.get("playable") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        mtype = str(msg_row["media_type"] or "document").lower()
        media_url = str(msg_row["media_url"] or "").strip()
        resolved_local: Path | None = None
        resolved_mime: str | None = msg_row["media_mime"]

        if media_url.startswith("/media/inbox/"):
            local_file = INBOX_MEDIA_DIR / Path(media_url).name
            if local_file.exists() and local_file.is_file():
                resolved_local = local_file

        if resolved_local is None:
            INBOX_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
            ext = ".ogg" if mtype == "voice" else (".mp4" if mtype in ("video", "video_note") else (".jpg" if mtype == "photo" else ".bin"))
            tg_mid_val = int(msg_row["telegram_message_id"] or telegram_message_id)
            dest_path = INBOX_MEDIA_DIR / f"dlg{dialog_id}_msg{tg_mid_val}{ext}"
            wav_cand = INBOX_MEDIA_DIR / f"dlg{dialog_id}_msg{tg_mid_val}.wav"
            if wav_cand.exists() and wav_cand.is_file():
                resolved_local = wav_cand
                resolved_mime = resolved_mime or "audio/wav"
            elif dest_path.exists() and dest_path.is_file():
                resolved_local = dest_path
            else:
                try:
                    gateway = _resolve_dialog_gateway(dialog_id, request)
                except Exception:
                    gateway = None
                if gateway is not None and hasattr(gateway, "download_message_media"):
                    dl_res = await gateway.download_message_media(
                        msg_row["session_path"],
                        int(msg_row["peer_id"]),
                        tg_mid_val,
                        str(dest_path),
                    )
                    if isinstance(dl_res, dict) and dl_res.get("file_path"):
                        actual_path = Path(dl_res["file_path"])
                        if actual_path.exists():
                            rel_url = f"/media/inbox/{actual_path.name}"
                            with locked_conn(conn):
                                conn.execute(
                                    "UPDATE messages SET media_url = ? WHERE id = ?",
                                    (rel_url, int(msg_row["id"])),
                                )
                                conn.commit()
                            resolved_local = actual_path
                            resolved_mime = dl_res.get("media_mime") or resolved_mime

        if playable_flag and mtype in ("voice", "audio"):
            raw_bytes = resolved_local.read_bytes() if (resolved_local and resolved_local.exists()) else b""
            cache_key = f"dlg{dialog_id}_msg{telegram_message_id}"
            wav_bytes = ensure_playable_voice_wav(
                raw_bytes,
                cache_key=cache_key,
                text_hint=str(msg_row["text"] or ""),
            )
            if wav_bytes:
                cached_wav = INBOX_MEDIA_DIR / "playable" / f"{cache_key}.wav"
                if cached_wav.is_file():
                    resp = build_range_response(cached_wav, range_header, media_type="audio/wav")
                    resp.headers["Cache-Control"] = "no-store"
                    return resp
                return Response(
                    content=wav_bytes,
                    media_type="audio/wav",
                    headers={"Accept-Ranges": "bytes", "Cache-Control": "no-store"},
                )

        if resolved_local is not None and resolved_local.exists():
            guessed_mime, _ = mimetypes.guess_type(resolved_local.name)
            return build_range_response(
                resolved_local,
                range_header,
                media_type=resolved_mime or guessed_mime or "application/octet-stream",
            )

        raise HTTPException(status_code=404, detail="Медиафайл недоступен")

    @app.post("/api/dialogs/{dialog_id}/messages/{msg_id}/reaction")
    @app.post("/api/dialogs/{dialog_id}/messages/{msg_id}/reactions")
    @app.post("/api/dialogs/{dialog_id}/messages/{msg_id}/react")
    async def dialog_message_reaction(
        dialog_id: int,
        msg_id: int,
        body: ReactionIn,
        request: Request,
    ):
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        actor = _resolve_crm_actor(request, fallback="Владислав")
        return await _call_async(
            react_dialog_message,
            conn,
            dialog_id,
            msg_id,
            body.emoji,
            gateway=gateway,
            actor=actor,
        )

    @app.post("/api/dialogs/{dialog_id}/messages/{msg_id}/forward")
    async def dialog_message_forward(
        dialog_id: int,
        msg_id: int,
        body: ForwardIn,
        request: Request,
    ):
        target_id = body.target_dialog_id if body.target_dialog_id is not None else body.to_dialog_id
        if target_id is None:
            raise HTTPException(status_code=400, detail="Укажите target_dialog_id")
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        res = await _call_async(
            forward_dialog_message,
            conn,
            dialog_id,
            msg_id,
            int(target_id),
            gateway=gateway,
        )
        return res

    @app.delete("/api/dialogs/{dialog_id}/messages/{msg_id}")
    async def dialog_message_delete(
        dialog_id: int,
        msg_id: int,
        request: Request,
        revoke: int = 1,
    ):
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        actor = _resolve_crm_actor(request, fallback="Влад")
        return await _call_async(
            delete_dialog_message_action,
            conn,
            dialog_id,
            msg_id,
            revoke=bool(int(revoke)),
            gateway=gateway,
            actor=actor,
        )

    @app.post("/api/dialogs/{dialog_id}/messages/{msg_id}/pin")
    async def dialog_message_pin(
        dialog_id: int,
        msg_id: int,
        request: Request,
        body: PinIn | None = None,
    ):
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        if body is not None and body.unpin is not None:
            eff_unpin = bool(body.unpin)
        elif body is not None and body.pinned is not None:
            eff_unpin = not bool(body.pinned)
        else:
            eff_unpin = False
        return await _call_async(
            pin_dialog_message_action,
            conn,
            dialog_id,
            msg_id,
            unpin=eff_unpin,
            gateway=gateway,
        )

    @app.post("/api/dialogs/{dialog_id}/messages/{msg_id}/transcribe")
    async def dialog_message_transcribe(
        dialog_id: int,
        msg_id: int,
        request: Request,
    ):
        conn = request.app.state.conn
        gateway = _resolve_dialog_gateway(dialog_id, request)
        return await _call_async(
            transcribe_dialog_message_action,
            conn,
            dialog_id,
            msg_id,
            gateway=gateway,
        )

    @app.post("/api/dialogs/{dialog_id}/typing")
    async def dialog_typing_action(
        dialog_id: int,
        request: Request,
        body: TypingIn | None = None,
    ):
        conn = request.app.state.conn
        action = str(body.action if body is not None else "typing").strip().lower() or "typing"
        with locked_conn(conn):
            dialog, account, peer_target = _resolve_dialog_and_peer(conn, dialog_id)
        try:
            gateway = _resolve_dialog_gateway(dialog_id, request)
        except HTTPException as exc:
            if exc.status_code in (400, 409, 503):
                gateway = None
            else:
                raise
        if gateway is not None and hasattr(gateway, "send_typing_action") and account.get("status") == "connected":
            try:
                await gateway.send_typing_action(account["session_path"], peer_target, action=action)
            except Exception as exc:
                _runtime_logger.debug("send_typing_action skipped: %s", exc)
        actor = _resolve_crm_actor(request, fallback="Влад")
        request.app.state.inbox_hub.publish_event(
            int(dialog["account_id"]),
            "peer_typing",
            {"dialog_id": int(dialog_id), "action": action, "user_name": actor},
        )
        return {"ok": True, "dialog_id": int(dialog_id), "action": action}

    @app.post("/api/dialogs/{dialog_id}/presence")
    def dialog_presence_post(
        dialog_id: int,
        request: Request,
        body: PresenceIn | None = None,
    ):
        conn = request.app.state.conn
        actor = (
            str(body.user_name).strip()
            if (body is not None and body.user_name and str(body.user_name).strip())
            else _resolve_crm_actor(request, fallback="Влад")
        )
        action = str(body.action if body is not None else "viewing").strip() or "viewing"

        def _upsert_and_list(c):
            _ensure_v7_schema(c)
            dlg = c.execute("SELECT id, account_id FROM dialogs WHERE id = ?", (int(dialog_id),)).fetchone()
            if dlg is None:
                raise LookupError("dialog")
            upsert_dialog_presence(c, dialog_id, actor, action)
            users = list_dialog_presence(c, dialog_id)
            return int(dlg["account_id"]), users

        acc_id, users = _call(_upsert_and_list, conn)
        request.app.state.inbox_hub.publish_event(
            acc_id,
            "team_presence",
            {"dialog_id": int(dialog_id), "users": users},
        )
        return {"ok": True, "dialog_id": int(dialog_id), "users": users, "presence": users}

    @app.get("/api/dialogs/{dialog_id}/presence")
    def dialog_presence_get(dialog_id: int, request: Request):
        users = _call(list_dialog_presence, request.app.state.conn, dialog_id)
        return {"dialog_id": int(dialog_id), "users": users, "presence": users}

    @app.post("/api/dialogs/{dialog_id}/chat-state")
    @app.post("/api/dialogs/{dialog_id}/state")
    @app.patch("/api/dialogs/{dialog_id}/state")
    @app.patch("/api/dialogs/{dialog_id}")
    def dialog_chat_state(dialog_id: int, body: ChatStateIn, request: Request):
        eff_pinned = body.pinned if body.pinned is not None else body.is_pinned_chat
        res = _call(
            set_dialog_chat_state,
            request.app.state.conn,
            dialog_id,
            pinned=eff_pinned,
            muted=body.muted,
            archived=body.archived,
        )
        return {"ok": True, **res}

    @app.get("/api/dialogs/{dialog_id}/notes")
    def dialog_notes_list(dialog_id: int, request: Request):
        def _fetch_notes(c):
            if c.execute("SELECT 1 FROM dialogs WHERE id = ?", (int(dialog_id),)).fetchone() is None:
                raise LookupError("dialog")
            return list_internal_notes(c, dialog_id)

        return _call(_fetch_notes, request.app.state.conn)

    @app.post("/api/dialogs/{dialog_id}/notes")
    def dialog_notes_create(dialog_id: int, body: InternalNoteIn, request: Request):
        conn = request.app.state.conn
        author = (
            str(body.author_user).strip()
            if (body.author_user and str(body.author_user).strip())
            else _resolve_crm_actor(request, fallback="Влад")
        )
        note = _call(
            create_internal_note,
            conn,
            dialog_id,
            author,
            body.body,
            mentions=body.mentions,
        )
        if isinstance(note, dict) and note.get("mentions"):
            request.app.state.inbox_hub.publish_event(
                0,
                "notification",
                {"dialog_id": int(dialog_id), "kind": "mention", "note_id": note.get("id")},
            )
            opener = getattr(request.app.state, "digest_opener", None)
            with locked_conn(conn):
                pending_rows = conn.execute(
                    """
                    SELECT id FROM notifications
                    WHERE dialog_id = ? AND kind = 'mention' AND tg_sent_at IS NULL
                    ORDER BY id DESC
                    LIMIT 10
                    """,
                    (int(dialog_id),),
                ).fetchall()
            for nrow in pending_rows:
                forward_urgent_notification_to_bot(
                    conn, int(nrow["id"]), opener=opener
                )
        return note

    @app.get("/api/media-snippets")
    def media_snippets_list(request: Request):
        return _call(list_media_snippets, request.app.state.conn)

    @app.get("/api/notifications")
    def notifications_list(
        request: Request,
        unread_only: int = 0,
        user_target: str = "all",
    ):
        return _call(
            list_notifications,
            request.app.state.conn,
            user_target=user_target,
            unread_only=bool(int(unread_only)),
        )

    @app.post("/api/notifications/read")
    def notifications_mark_read(
        request: Request,
        body: NotificationReadIn | None = None,
    ):
        target_id = None
        if body is not None:
            target_id = body.id if body.id is not None else body.notification_id
        res = _call(mark_notification_read, request.app.state.conn, notif_id=target_id)
        return {"ok": True, **res}

    @app.post("/api/notifications/{notif_id}/read")
    def notification_single_mark_read(notif_id: int, request: Request):
        res = _call(mark_notification_read, request.app.state.conn, notif_id=notif_id)
        return {"ok": True, **res}

    @app.get("/api/outreach/schedule")
    def outreach_schedule_get(request: Request):
        return _call(get_outreach_schedule, request.app.state.conn)

    @app.put("/api/outreach/schedule")
    def outreach_schedule_put(body: OutreachScheduleIn, request: Request):
        return _call(
            update_outreach_schedule,
            request.app.state.conn,
            body.timezone,
            body.days,
            autopilot_enabled=body.autopilot_enabled,
        )

    @app.get("/api/outreach/autopilot")
    def outreach_autopilot_get(request: Request):
        return _call(get_autopilot_status, request.app.state.conn)

    @app.post("/api/outreach/autopilot")
    @app.put("/api/outreach/autopilot")
    @app.patch("/api/outreach/autopilot")
    def outreach_autopilot_set(body: OutreachAutopilotIn, request: Request):
        return _call(
            set_autopilot_enabled,
            request.app.state.conn,
            body.enabled,
            activate_drafts=body.activate_drafts,
        )

    @app.post("/api/outreach/autopilot/tick")
    async def outreach_autopilot_tick(
        request: Request, body: OutreachAutopilotTickIn | None = None
    ):
        max_send = body.max_send_per_campaign if body is not None else 1
        respect_delays = body.respect_delays if body is not None else True
        force = body.force if body is not None else False
        return await _call_async(
            run_autopilot_tick,
            request.app.state.conn,
            gateway=_resolve_app_gateway(request.app, "telegram"),
            wa_gateway=_resolve_app_gateway(request.app, "whatsapp"),
            max_send_per_campaign=max_send,
            respect_delays=respect_delays,
            force=force,
        )

    @app.post("/api/outreach/upload-image")
    @app.post("/api/outreach/media")
    async def outreach_upload_image(request: Request):
        import base64
        import hashlib
        import re
        from app.db import OUTREACH_MEDIA_DIR

        content_type = str(request.headers.get("content-type") or "").lower()
        raw_bytes: bytes = b""
        filename_in = "image.png"
        mime_ext = ""

        if "multipart/form-data" in content_type:
            raw_body = await request.body()
            # Simple RFC2046 boundary parser so python-multipart is optional
            boundary = ""
            for part_kv in content_type.split(";"):
                part_kv = part_kv.strip()
                if part_kv.startswith("boundary="):
                    boundary = part_kv.split("=", 1)[1].strip('"')
                    break
            if boundary:
                delim = f"--{boundary}".encode("latin-1")
                for chunk in raw_body.split(delim):
                    if b"Content-Disposition:" not in chunk:
                        continue
                    head_bytes, sep, body_bytes = chunk.partition(b"\r\n\r\n")
                    if not sep:
                        continue
                    if body_bytes.endswith(b"\r\n"):
                        body_bytes = body_bytes[:-2]
                    head_text = head_bytes.decode("utf-8", errors="ignore")
                    m_fn = re.search(r'filename="([^"]+)"', head_text)
                    if m_fn:
                        filename_in = m_fn.group(1).strip() or "image.png"
                    raw_bytes = body_bytes
                    break
        else:
            try:
                payload = await request.json()
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="Ожидается объект JSON")
            raw_data = str(payload.get("data_url") or payload.get("base64") or "").strip()
            filename_in = str(payload.get("filename") or "image.png").strip()
            if not raw_data:
                raise HTTPException(status_code=400, detail="Передайте файл картинки")
            if raw_data.startswith("data:"):
                header, _, b64_part = raw_data.partition(",")
                raw_data = b64_part.strip()
                if "image/jpeg" in header or "image/jpg" in header:
                    mime_ext = ".jpg"
                elif "image/png" in header:
                    mime_ext = ".png"
                elif "image/webp" in header:
                    mime_ext = ".webp"
                elif "image/gif" in header:
                    mime_ext = ".gif"
            try:
                raw_bytes = base64.b64decode(raw_data, validate=False)
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Некорректные данные изображения") from exc

        ext = Path(filename_in).suffix.lower() or mime_ext or ".png"
        if ext == ".jpeg":
            ext = ".jpg"
        if ext not in {".png", ".jpg", ".webp", ".gif"}:
            raise HTTPException(
                status_code=400,
                detail="Поддерживаются форматы PNG, JPG, WEBP и GIF",
            )
        if not raw_bytes:
            raise HTTPException(status_code=400, detail="Пустой файл изображения")
        if len(raw_bytes) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Размер картинки не должен превышать 10 МБ")
        digest = hashlib.sha1(raw_bytes).hexdigest()[:16]
        out_name = f"{digest}{ext}"
        OUTREACH_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        out_path = OUTREACH_MEDIA_DIR / out_name
        out_path.write_bytes(raw_bytes)
        media_url = f"/media/outreach/{out_name}"
        return {
            "ok": True,
            "image_url": media_url,
            "url": media_url,
            "filename": filename_in,
            "size": len(raw_bytes),
        }

    @app.get("/media/outreach/{filename}")
    def outreach_media_get(filename: str):
        from app.db import resolve_outreach_media

        safe_name = Path(filename).name
        resolved = resolve_outreach_media(f"/media/outreach/{safe_name}")
        target = resolved if isinstance(resolved, Path) else None
        if target is None or not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail="Картинка не найдена")
        return FileResponse(target)

    @app.post("/api/campaigns/preview-csv")
    def campaigns_preview_csv(body: CampaignCsvIn):
        return _call(preview_campaign_csv, body.csv_text)

    @app.get("/api/campaigns")
    async def campaigns_list(request: Request, include_recipients: bool = True):
        return await _call_ro_async(
            request.app.state.conn,
            _fetch_campaigns_payload,
            include_recipients=include_recipients,
        )

    @app.get("/api/campaigns/sample-csv")
    def campaigns_sample_csv():
        return {
            "csv_text": (
                "username,first_name,company,role,hook,step1_text\n"
                "alex_ugc,Alex,ConsumerAI App,Founder,B2C short-form Reels test,"
                "\"Hey Alex, saw ConsumerAI App on Product Hunt — happy to share 3 UGC Reel hooks.\"\n"
            )
        }

    @app.post("/api/campaigns")
    def campaigns_create(body: CampaignIn, request: Request):
        return _call(
            create_campaign,
            request.app.state.conn,
            name=body.name,
            account_id=body.account_id,
            daily_limit=body.daily_limit,
            steps=body.steps,
            account_ids=body.account_ids,
            status=body.status,
            leadgen_enabled=body.leadgen_enabled,
            leadgen_daily_quota=body.leadgen_daily_quota,
            leadgen_sources=body.leadgen_sources,
        )

    @app.get("/api/campaigns/{campaign_id}")
    async def campaigns_get(campaign_id: int, request: Request):
        raw_bytes = await _call_ro_async(
            request.app.state.conn,
            _fetch_campaign_detail_json_bytes,
            campaign_id,
        )
        return Response(content=raw_bytes, media_type="application/json")

    @app.get("/api/campaigns/{campaign_id}/templates")
    def campaigns_templates_get(campaign_id: int, request: Request):
        return _call(_read_campaign_templates, request.app.state.conn, campaign_id)

    @app.put("/api/campaigns/{campaign_id}/templates")
    async def campaigns_templates_put(campaign_id: int, request: Request):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
        return _call(_save_campaign_templates, request.app.state.conn, campaign_id, payload)

    @app.delete("/api/campaigns/{campaign_id}")
    def campaigns_delete(campaign_id: int, request: Request):
        _require_admin_or_mcp_auth(request)
        return _call(delete_campaign, request.app.state.conn, campaign_id)

    @app.put("/api/campaigns/{campaign_id}")
    def campaigns_update(campaign_id: int, body: CampaignUpdateIn, request: Request):
        return _call(
            update_campaign,
            request.app.state.conn,
            campaign_id,
            name=body.name,
            account_id=body.account_id,
            daily_limit=body.daily_limit,
            status=body.status,
            steps=body.steps,
            account_ids=body.account_ids,
            leadgen_enabled=body.leadgen_enabled,
            leadgen_daily_quota=body.leadgen_daily_quota,
            leadgen_sources=body.leadgen_sources,
        )

    @app.post("/api/campaigns/{campaign_id}/csv")
    def campaigns_csv(campaign_id: int, body: CampaignCsvIn, request: Request):
        return _call(
            import_campaign_csv,
            request.app.state.conn,
            campaign_id,
            body.csv_text,
            column_mapping=body.column_mapping,
        )

    @app.post("/api/campaigns/{campaign_id}/from-leads")
    def campaigns_from_leads(
        campaign_id: int, body: CampaignFromLeadsIn, request: Request
    ):
        return _call(
            enroll_leads_from_crm,
            request.app.state.conn,
            campaign_id,
            lead_ids=body.lead_ids,
            status=body.status,
            folder_id=body.folder_id,
        )

    @app.post("/api/campaigns/{campaign_id}/run")
    async def campaigns_run(
        campaign_id: int, request: Request, body: CampaignRunIn | None = None
    ):
        max_send = body.max_send if body is not None else None
        respect_delays = bool(body.respect_delays) if body is not None else False
        dry_run = bool(body.dry_run) if body is not None else False
        conn = request.app.state.conn
        if dry_run:
            return _call(
                preview_outreach_batch,
                conn,
                campaign_id,
                max_send=max_send,
                respect_delays=respect_delays,
                strict=True,
            )
        with locked_conn(conn):
            camp_row = conn.execute(
                """
                SELECT a.session_path, a.provider, c.account_ids_json
                FROM campaigns c
                LEFT JOIN accounts a ON a.id = c.account_id
                WHERE c.id = ?
                """,
                (campaign_id,),
            ).fetchone()
            session_path = camp_row["session_path"] if camp_row else None
            provider = camp_row["provider"] if camp_row else None
            if camp_row and not session_path and camp_row["account_ids_json"]:
                try:
                    acc_ids = json.loads(camp_row["account_ids_json"])
                    if isinstance(acc_ids, list) and acc_ids:
                        acc_row = conn.execute(
                            "SELECT session_path, provider FROM accounts WHERE id = ?",
                            (int(acc_ids[0]),),
                        ).fetchone()
                        if acc_row:
                            session_path = acc_row["session_path"]
                            provider = acc_row["provider"]
                except Exception:
                    pass
            tg_id, tg_hash = _resolve_tg_creds(conn)
        has_tg_creds = bool(tg_id and tg_hash)
        wa_gateway = _gateway_for_provider(request, "whatsapp")
        if (
            camp_row
            and request.app.state.gateway is None
            and str(session_path or "").startswith("data/sessions/demo")
        ):
            gateway = None
        elif camp_row and str(provider or "").strip().lower() == "whatsapp":
            gateway = (
                request.app.state.gateway
                if request.app.state.gateway is not None
                else (_gateway(request) if has_tg_creds else None)
            )
        elif (
            camp_row
            and request.app.state.gateway is None
            and not has_tg_creds
        ):
            gateway = None
        elif camp_row and session_path:
            gateway = _gateway(request)
        else:
            gateway = request.app.state.gateway
        return await _call_async(
            run_campaign_batch,
            conn,
            campaign_id,
            gateway=gateway,
            max_send=max_send,
            respect_delays=respect_delays,
            wa_gateway=wa_gateway,
        )

    @app.get("/api/analytics/summary")
    async def analytics_summary(request: Request, period: str = "30d", fresh: int = 0):
        clean_period = str(period or "30d").strip() or "30d"
        conn = request.app.state.conn
        cache = getattr(request.app.state, "_analytics_summary_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            request.app.state._analytics_summary_cache = cache
        analytics_seq = int(getattr(request.app.state, "_analytics_write_seq", 0))
        now_mono = time.monotonic()
        if int(fresh or 0) != 1 and not _conn_has_uncommitted_tx(conn):
            entry = cache.get(clean_period)
            if entry is not None:
                cached_at, cached_seq, cached_bytes = entry
                if cached_seq == analytics_seq:
                    age = now_mono - float(cached_at)
                    if age < 45.0:
                        return Response(content=cached_bytes, media_type="application/json")
                    if age < 180.0:
                        inflight = getattr(request.app.state, "_analytics_refresh_inflight", None)
                        bg_tasks = getattr(request.app.state, "_analytics_bg_tasks", None)
                        if (
                            isinstance(inflight, set)
                            and isinstance(bg_tasks, set)
                            and clean_period not in inflight
                        ):
                            inflight.add(clean_period)

                            async def _bg_refresh_analytics(
                                p_key: str = clean_period, target_seq: int = analytics_seq
                            ):
                                try:
                                    refreshed_bytes = await _call_ro_async(
                                        conn,
                                        _get_analytics_summary_json_bytes,
                                        period=p_key,
                                    )
                                    if (
                                        int(getattr(request.app.state, "_analytics_write_seq", 0))
                                        == target_seq
                                    ):
                                        cache[p_key] = (time.monotonic(), target_seq, refreshed_bytes)
                                except Exception:
                                    pass
                                finally:
                                    inflight.discard(p_key)

                            bg_task = asyncio.create_task(_bg_refresh_analytics())
                            bg_tasks.add(bg_task)
                            bg_task.add_done_callback(bg_tasks.discard)
                        return Response(content=cached_bytes, media_type="application/json")
        payload_bytes = await _call_ro_async(
            conn,
            _get_analytics_summary_json_bytes,
            period=clean_period,
        )
        if (
            not _conn_has_uncommitted_tx(conn)
            and int(getattr(request.app.state, "_analytics_write_seq", 0)) == analytics_seq
        ):
            cache[clean_period] = (time.monotonic(), analytics_seq, payload_bytes)
        return Response(content=payload_bytes, media_type="application/json")

    @app.get("/api/analytics/leadgen-daily")
    async def analytics_leadgen_daily(request: Request, period: str = "30d", fresh: int = 0):
        clean_period = str(period or "30d").strip() or "30d"
        conn = request.app.state.conn
        can_cache = not _conn_has_uncommitted_tx(conn)
        lg_cache = getattr(request.app.state, "_leadgen_daily_cache", None)
        if not isinstance(lg_cache, dict):
            lg_cache = {}
            request.app.state._leadgen_daily_cache = lg_cache
        analytics_seq = int(getattr(request.app.state, "_analytics_write_seq", 0))
        if can_cache and int(fresh or 0) != 1:
            entry = lg_cache.get(clean_period)
            if entry is not None:
                c_at, c_seq, c_bytes = entry
                if c_seq == analytics_seq and (time.monotonic() - c_at) < 45.0:
                    return Response(content=c_bytes, media_type="application/json")
        raw_bytes = await _call_ro_async(
            conn,
            _get_leadgen_daily_json_bytes,
            period=clean_period,
        )
        if (
            can_cache
            and not _conn_has_uncommitted_tx(conn)
            and int(getattr(request.app.state, "_analytics_write_seq", 0)) == analytics_seq
        ):
            lg_cache[clean_period] = (time.monotonic(), analytics_seq, raw_bytes)
        return Response(content=raw_bytes, media_type="application/json")

    @app.get("/api/analytics/outreach-report")
    async def analytics_outreach_report(
        request: Request,
        period: str = "7d",
        title: str | None = None,
    ):
        try:
            return await _call_ro_async(
                request.app.state.conn,
                build_outreach_period_report,
                period=period,
                title=title,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/analytics/deep-outreach")
    def analytics_deep_outreach(
        request: Request,
        bucket: str = "waiting",
        limit: int = 50,
        offset: int = 0,
        account: str | None = None,
    ):
        return _call(
            get_deep_outreach_bucket,
            request.app.state.conn,
            bucket=bucket,
            limit=limit,
            offset=offset,
            account=account,
        )

    @app.get("/api/analytics/outreach-funnel")
    def analytics_outreach_funnel(
        request: Request,
        campaign_id: int | None = None,
        days: int = 14,
        stage: str = "all",
        variant: str = "all",
        q: str = "",
        limit: int = 150,
    ):
        return _call(
            get_outreach_funnel,
            request.app.state.conn,
            campaign_id=campaign_id,
            days=days,
            stage=stage,
            variant=variant,
            q=q,
            limit=limit,
        )

    @app.get("/api/analytics/ab-rp100")
    def analytics_ab_rp100(
        request: Request,
        campaign_id: int | None = None,
        days: int = 30,
    ):
        try:
            funnel_mod = importlib.import_module("app.funnel_analytics")
        except ImportError:
            return _wave_c_module_unavailable(
                "app.funnel_analytics",
                "compute_stratified_ab_report / compute_rp100_and_source_weights",
            )

        ab_fn = getattr(funnel_mod, "compute_stratified_ab_report", None)
        rp100_fn = getattr(funnel_mod, "compute_rp100_and_source_weights", None)
        if not callable(ab_fn) and not callable(rp100_fn):
            return _wave_c_module_unavailable(
                "app.funnel_analytics",
                "compute_stratified_ab_report / compute_rp100_and_source_weights",
            )
        eff_days = max(1, min(365, int(days)))
        ab_report = (
            _call(ab_fn, request.app.state.conn, campaign_id=campaign_id)
            if callable(ab_fn)
            else None
        )
        rp100_report = (
            _call(rp100_fn, request.app.state.conn, days=eff_days)
            if callable(rp100_fn)
            else None
        )
        sources = (
            (rp100_report.get("sources") or rp100_report.get("rows") or [])
            if isinstance(rp100_report, dict)
            else []
        )
        weights_dict = (
            rp100_report.get("weights")
            if isinstance(rp100_report, dict) and isinstance(rp100_report.get("weights"), dict)
            else (
                rp100_report.get("source_weights")
                if isinstance(rp100_report, dict) and isinstance(rp100_report.get("source_weights"), dict)
                else {}
            )
        )
        return {
            "ok": True,
            "campaign_id": campaign_id,
            "days": eff_days,
            "ab_report": ab_report,
            "rp100": rp100_report,
            "sources": sources,
            "weights": weights_dict,
            "source_weights": weights_dict,
        }

    @app.post("/api/webhooks/calcom")
    async def webhook_calcom(request: Request):
        raw_body = await request.body()
        _verify_webhook_hmac_or_raise(
            request,
            raw_body,
            env_var="CALCOM_WEBHOOK_SECRET",
            signature_headers=(
                "x-cal-signature-256",
                "x-webhook-signature",
            ),
        )
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Ожидается объект JSON")
        try:
            funnel_mod = importlib.import_module("app.funnel_analytics")
        except ImportError:
            return _wave_c_module_unavailable(
                "app.funnel_analytics", "record_calcom_booking"
            )

        record_fn = getattr(funnel_mod, "record_calcom_booking", None)
        if not callable(record_fn):
            return _wave_c_module_unavailable(
                "app.funnel_analytics", "record_calcom_booking"
            )
        return _call(record_fn, request.app.state.conn, payload)

    @app.post("/api/webhooks/waha")
    async def webhook_waha(request: Request):
        expected_secret = os.getenv("WAHA_WEBHOOK_SECRET", "").strip()
        provided_secret = str(
            request.headers.get("x-waha-webhook-secret") or ""
        ).strip()
        if not expected_secret or not provided_secret or not hmac.compare_digest(
            expected_secret, provided_secret
        ):
            raise HTTPException(status_code=401, detail="Неверный секрет вебхука WAHA")
        raw_body = await request.body()
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Ожидается объект JSON")
        from app.whatsapp_gateway import parse_waha_webhook_event, session_name_for

        parsed = parse_waha_webhook_event(payload)
        if parsed is None:
            return {"ok": True, "ignored": True}
        target_session = str(parsed.get("session") or "default").strip() or "default"
        with locked_conn(request.app.state.conn):
            wa_rows = request.app.state.conn.execute(
                """
                SELECT id, session_path FROM accounts
                WHERE COALESCE(provider, 'telegram') = 'whatsapp'
                  AND status = 'connected'
                ORDER BY id ASC
                """
            ).fetchall()
        matched_account_id: int | None = None
        for r in wa_rows:
            if session_name_for(r["session_path"]) == target_session:
                matched_account_id = int(r["id"])
                break
        if matched_account_id is None and target_session == "default" and len(wa_rows) == 1:
            matched_account_id = int(wa_rows[0]["id"])
        if matched_account_id is None:
            return {"ok": True, "ignored": True, "reason": "account_not_found"}
        dialog = await _run_db_sync(
            request.app.state.conn,
            apply_incoming,
            request.app.state.conn,
            matched_account_id,
            parsed,
        )
        if isinstance(dialog, dict):
            request.app.state.inbox_hub.publish(matched_account_id, dialog)
        return {
            "ok": True,
            "account_id": matched_account_id,
            "dialog_id": dialog.get("id") if isinstance(dialog, dict) else None,
        }

    @app.post("/api/whatsapp/check-exists")
    async def whatsapp_check_exists(request: Request):
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Ожидается объект JSON")
        raw_phones = body.get("phones")
        if not isinstance(raw_phones, list):
            raise HTTPException(status_code=400, detail="Передайте список phones")
        phones = [str(p or "").strip() for p in raw_phones if str(p or "").strip()]
        if not phones:
            return {"results": []}
        wa_gw = _resolve_app_gateway(request.app, "whatsapp")
        if wa_gw is None:
            raise HTTPException(
                status_code=503,
                detail="WhatsApp-шлюз WAHA не настроен (задайте WAHA_BASE_URL)",
            )
        req_account_id = body.get("account_id")
        session_path = "data/sessions/wa_default.session"
        with locked_conn(request.app.state.conn):
            if req_account_id is not None:
                row = request.app.state.conn.execute(
                    """
                    SELECT session_path FROM accounts
                    WHERE id = ? AND COALESCE(provider, 'telegram') = 'whatsapp'
                    """,
                    (int(req_account_id),),
                ).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="WhatsApp аккаунт не найден")
                session_path = str(row["session_path"] or session_path)
            else:
                row = request.app.state.conn.execute(
                    """
                    SELECT session_path FROM accounts
                    WHERE COALESCE(provider, 'telegram') = 'whatsapp'
                      AND status = 'connected'
                    ORDER BY id ASC LIMIT 1
                    """
                ).fetchone()
                if row is not None and row["session_path"]:
                    session_path = str(row["session_path"])
        try:
            results = await wa_gw.check_numbers(
                session_path,
                phones,
                conn=request.app.state.conn,
            )
        except GatewayError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"results": results}

    def _require_admin_or_mcp_auth(request: Request) -> None:
        from app.crm_auth import resolve_request_crm_user

        if has_valid_mcp_api_key(request):
            return
        with locked_conn(request.app.state.conn):
            user = resolve_request_crm_user(request.app.state.conn, request)
        if user is None:
            raise HTTPException(
                status_code=401, detail="Требуется авторизация CRM или MCP_API_KEY"
            )
        if user.get("role") != "admin":
            raise HTTPException(
                status_code=403, detail="Доступ только для администратора"
            )

    @app.post("/api/analytics/sync-read-receipts")
    async def analytics_sync_read_receipts(request: Request, account_id: int | None = None):
        _require_admin_or_mcp_auth(request)
        res = await sync_live_tg_read_receipts_once(
            request.app, account_id=account_id, limit=80
        )
        if int(res.get("updated_recipients") or 0) > 0:
            from app.cloud_persistence import schedule_cloud_backup

            schedule_cloud_backup(request.app)
        return res

    @app.post("/api/campaigns/sync-recipient-drafts")
    async def campaigns_sync_recipient_drafts(request: Request):
        from app.funnel_analytics import sync_untouched_recipient_drafts

        _require_admin_or_mcp_auth(request)
        payload = await request.json()
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise HTTPException(status_code=400, detail="items list is required")
        res = _call(sync_untouched_recipient_drafts, request.app.state.conn, items)
        if int(res.get("updated") or 0) > 0 and not is_ephemeral_runtime():
            from app.cloud_persistence import schedule_cloud_backup

            schedule_cloud_backup(request.app)
        return res

    class CloudCredentialsIn(BaseModel):
        account_id: str | None = None
        access_key: str | None = None
        secret_key: str | None = None
        bucket: str | None = None

    @app.get("/api/cloud/status")
    def cloud_status_get(request: Request):
        from app.cloud_persistence import get_cloud_status

        return _call(get_cloud_status, request.app.state.conn)

    @app.post("/api/cloud/backup")
    def cloud_backup_run(request: Request):
        from app.cloud_persistence import backup_to_cloud

        return _call_isolated_db(request.app.state.conn, backup_to_cloud)

    @app.post("/api/cloud/restore")
    async def cloud_restore_run(request: Request):
        from app.cloud_persistence import restore_from_cloud

        conn_obj = request.app.state.conn
        with locked_conn(conn_obj):
            res = _call(restore_from_cloud, force=True, live_conn=conn_obj)
            if isinstance(res, dict) and res.get("restored"):
                init_db(conn_obj)
                ensure_funnel_columns(conn_obj)
                _heal_crm_hygiene_safe(conn_obj)
                restore_disk_sessions(conn_obj)
                gw = getattr(request.app.state, "gateway", None)
                if gw is not None and hasattr(gw, "_session_strings"):
                    gw._session_strings.clear()
                    _seed_gateway_session_strings(conn_obj, gw)
        return res

    @app.post("/api/cloud/credentials")
    def cloud_credentials_set(body: CloudCredentialsIn, request: Request):
        from app.cloud_persistence import backup_to_cloud
        from app.db import utc_now

        now = utc_now()
        conn_obj = request.app.state.conn
        with locked_conn(conn_obj):
            for kv_key, env_key, raw in (
                ("r2_account_id", "R2_ACCOUNT_ID", body.account_id),
                ("r2_access_key", "R2_ACCESS_KEY", body.access_key),
                ("r2_secret_key", "R2_SECRET_KEY", body.secret_key),
                ("r2_bucket", "R2_BUCKET", body.bucket),
            ):
                if raw is not None and str(raw).strip():
                    clean_v = str(raw).strip()
                    os.environ[env_key] = clean_v
                    conn_obj.execute(
                        """
                        INSERT INTO kv_settings (key, value, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                        """,
                        (kv_key, clean_v, now),
                    )
            conn_obj.commit()
        return _call(backup_to_cloud, conn_obj)

    @app.post("/api/pipeline/stages/airtable")
    def pipeline_stages_ensure_airtable(request: Request):
        from app.db import ensure_airtable_pipeline_stages

        return _call(ensure_airtable_pipeline_stages, request.app.state.conn)

    class CalendarEventIn(BaseModel):
        title: str
        start_at: str
        end_at: str | None = None
        event_type: str = "call"
        all_day: bool = False
        lead_id: int | None = None
        meet_link: str | None = None
        notes: str | None = None
        status: str = "scheduled"

    class CalendarEventPatch(BaseModel):
        title: str | None = None
        start_at: str | None = None
        end_at: str | None = None
        event_type: str | None = None
        all_day: bool | None = None
        lead_id: int | None = None
        meet_link: str | None = None
        notes: str | None = None
        status: str | None = None

    class CalendarRescheduleIn(BaseModel):
        uid: str | None = None
        item_kind: str | None = None
        item_id: int | None = None
        new_start_at: str
        new_end_at: str | None = None

    @app.get("/api/calendar")
    def calendar_list(
        request: Request,
        start_date: str | None = None,
        end_date: str | None = None,
        event_type: str | None = None,
        lead_id: int | None = None,
        include_completed: bool = True,
    ):
        from app.calendar_events import list_calendar_items

        return _call(
            list_calendar_items,
            request.app.state.conn,
            start_date=start_date,
            end_date=end_date,
            event_type=event_type,
            lead_id=lead_id,
            include_completed=include_completed,
        )

    @app.post("/api/calendar/events")
    def calendar_event_create(body: CalendarEventIn, request: Request):
        from app.calendar_events import create_calendar_event

        return _call(
            create_calendar_event,
            request.app.state.conn,
            title=body.title,
            start_at=body.start_at,
            end_at=body.end_at,
            event_type=body.event_type,
            all_day=body.all_day,
            lead_id=body.lead_id,
            meet_link=body.meet_link,
            notes=body.notes,
            status=body.status,
        )

    @app.patch("/api/calendar/events/{event_id}")
    def calendar_event_patch(
        event_id: int, body: CalendarEventPatch, request: Request
    ):
        from app.calendar_events import update_calendar_event

        fields = body.model_dump(exclude_unset=True)
        return _call(
            update_calendar_event,
            request.app.state.conn,
            event_id,
            **fields,
        )

    @app.delete("/api/calendar/events/{event_id}")
    def calendar_event_delete(event_id: int, request: Request):
        from app.calendar_events import delete_calendar_event

        return _call(delete_calendar_event, request.app.state.conn, event_id)

    @app.post("/api/calendar/reschedule")
    def calendar_item_reschedule(body: CalendarRescheduleIn, request: Request):
        from app.calendar_events import reschedule_calendar_item

        return _call(
            reschedule_calendar_item,
            request.app.state.conn,
            uid=body.uid,
            item_kind=body.item_kind,
            item_id=body.item_id,
            new_start_at=body.new_start_at,
            new_end_at=body.new_end_at,
        )

    class AiBotConfigIn(BaseModel):
        enabled: bool = True
        copilot_enabled: bool = True
        auto_qualify: bool = True
        goal: str = ""
        classifier_prompt: str = ""
        strategist_prompt: str = ""
        generator_prompt: str = ""
        selector_prompt: str = ""

    @app.get("/api/ai-bot/config")
    def ai_bot_config_get(request: Request):
        with locked_conn(request.app.state.conn):
            row = request.app.state.conn.execute(
                "SELECT value FROM kv_settings WHERE key = 'ai_bot_config'"
            ).fetchone()
        default_cfg = {
            "enabled": True,
            "copilot_enabled": True,
            "auto_qualify": True,
            "goal": "",
            "classifier_prompt": "",
            "strategist_prompt": "",
            "generator_prompt": "",
            "selector_prompt": "",
        }
        if row and row["value"]:
            try:
                parsed = json.loads(row["value"])
                if isinstance(parsed, dict):
                    default_cfg.update(parsed)
            except Exception:
                pass
        return {"ok": True, "config": default_cfg}

    @app.post("/api/ai-bot/config")
    def ai_bot_config_save(body: AiBotConfigIn, request: Request):
        cfg = body.model_dump()
        now = utc_now()
        with locked_conn(request.app.state.conn):
            request.app.state.conn.execute(
                """
                INSERT INTO kv_settings (key, value, updated_at)
                VALUES ('ai_bot_config', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (json.dumps(cfg, ensure_ascii=False), now),
            )
            request.app.state.conn.commit()
        return {"ok": True, "config": cfg}

    class NodeMavenConfigIn(BaseModel):
        api_key: str = ""
        user: str = ""
        password: str = ""
        host: str = "gate.nodemaven.com"
        port: int = 1080
        ttl: str | int = "24h"
        filter: str = "medium"
        default_country: str = "us"

    class ProxyProbeIn(BaseModel):
        account_id: int | None = None
        phone: str | None = None
        preset: str | None = None
        proxy_url: str | None = None

    @app.get("/api/proxy/nodemaven/config")
    def nodemaven_config_get(request: Request):
        from app.telegram_gateway import (
            build_nodemaven_proxy_url,
            infer_proxy_country,
            make_nodemaven_sid,
            mask_proxy_url,
            resolve_nodemaven_config,
        )

        conn = request.app.state.conn
        with locked_conn(conn):
            cfg = resolve_nodemaven_config(conn)
            rows = conn.execute(
                "SELECT id, phone, telegram_username, telegram_name, proxy_url, provider FROM accounts ORDER BY id"
            ).fetchall()
            accounts_preview = []
            for r in rows:
                aid = r["id"]
                phone = r["phone"]
                raw_proxy = str(r["proxy_url"] or "").strip()
                nm_url = build_nodemaven_proxy_url(
                    account_key=aid,
                    phone=phone,
                    preset=raw_proxy or "auto",
                    conn=conn,
                )
                effective = nm_url or raw_proxy or None
                accounts_preview.append(
                    {
                        "account_id": aid,
                        "phone": phone,
                        "username": r["telegram_username"],
                        "title": r["telegram_name"],
                        "sid": make_nodemaven_sid(aid),
                        "country": infer_proxy_country(
                            phone=phone,
                            preset=raw_proxy or "auto",
                            default_country=(cfg or {}).get("default_country", "us"),
                        ),
                        "proxy_masked": mask_proxy_url(effective),
                    }
                )
        if not cfg:
            return {
                "ok": True,
                "configured": False,
                "host": "gate.nodemaven.com",
                "port": 1080,
                "ttl": "24h",
                "filter": "medium",
                "default_country": "us",
                "user_masked": None,
                "accounts": accounts_preview,
            }
        u = cfg["user"]
        user_masked = f"{u[:3]}***{u[-2:]}" if len(u) > 5 else "***"
        return {
            "ok": True,
            "configured": True,
            "host": cfg["host"],
            "port": cfg["port"],
            "ttl": cfg["ttl"],
            "filter": cfg["filter"],
            "default_country": cfg["default_country"],
            "user_masked": user_masked,
            "accounts": accounts_preview,
        }

    @app.post("/api/proxy/nodemaven/config")
    def nodemaven_config_save(body: NodeMavenConfigIn, request: Request):
        conn = request.app.state.conn
        now = utc_now()
        from app.telegram_gateway import _normalize_nodemaven_ttl

        pairs = {
            "nodemaven_user": body.user.strip(),
            "nodemaven_host": (body.host or "gate.nodemaven.com").strip(),
            "nodemaven_port": str(int(body.port or 1080)),
            "nodemaven_ttl": _normalize_nodemaven_ttl(body.ttl),
            "nodemaven_filter": (body.filter or "medium").strip().lower(),
            "nodemaven_default_country": (body.default_country or "us").strip().lower(),
        }
        if body.password.strip():
            pairs["nodemaven_pass"] = body.password.strip()
        if body.api_key.strip():
            pairs["nodemaven_api_key"] = body.api_key.strip()
        with locked_conn(conn):
            for k, v in pairs.items():
                conn.execute(
                    """
                    INSERT INTO kv_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, v, now),
                )
            conn.commit()
        gw = _resolve_app_gateway(request.app, "telegram")
        if gw is not None and hasattr(gw, "_proxies"):
            gw._proxies.clear()
        return nodemaven_config_get(request)

    @app.post("/api/proxy/nodemaven/test")
    async def nodemaven_proxy_test(body: ProxyProbeIn, request: Request):
        from app.telegram_gateway import (
            build_nodemaven_proxy_url,
            mask_proxy_url,
            probe_proxy_ip,
        )

        conn = request.app.state.conn
        target_url = (body.proxy_url or "").strip()
        if not target_url:
            acc_key: int | str = body.account_id or 1
            phone = body.phone
            preset = body.preset or "auto"
            with locked_conn(conn):
                if body.account_id:
                    row = conn.execute(
                        "SELECT id, phone, proxy_url FROM accounts WHERE id = ?",
                        (int(body.account_id),),
                    ).fetchone()
                    if row:
                        phone = phone or row["phone"]
                        preset = body.preset or row["proxy_url"] or "auto"
                target_url = (
                    build_nodemaven_proxy_url(
                        account_key=acc_key,
                        phone=phone,
                        preset=preset,
                        conn=conn,
                    )
                    or ""
                )
        if not target_url:
            return {
                "ok": False,
                "configured": False,
                "error": "Ключи NodeMaven ещё не заданы (NODEMAVEN_USER / NODEMAVEN_PASS)",
            }
        result = await probe_proxy_ip(target_url)
        result["configured"] = True
        result.setdefault("proxy_masked", mask_proxy_url(target_url))
        return result

    from app.leadgen_settings import (
        _resolve_state_dir,
        get_leadgen_config,
        get_leadgen_status,
        push_discovered_now,
        save_leadgen_config,
        sync_leadgen_campaigns,
    )

    @app.get("/api/leadgen/direct-leads")
    def leadgen_direct_leads_get(request: Request):
        jsonl_path = Path(_resolve_state_dir()) / "direct_x_leads.jsonl"
        items: list[dict] = []
        if jsonl_path.is_file():
            try:
                raw_text = jsonl_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                raw_text = ""
            for raw_line in raw_text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    items.append(parsed)
        return {"ok": True, "count": len(items), "items": items[-200:]}

    @app.get("/api/leadgen/direct-x-leads")
    def leadgen_direct_x_leads_get(
        request: Request,
        limit: int = 100,
        query: str = "",
        format: str = "json",
    ):
        from app.hygiene import export_direct_x_leads_csv, read_direct_x_leads

        payload = read_direct_x_leads(_resolve_state_dir(), limit=limit, query=query)
        if str(format or "").strip().lower() == "csv":
            csv_body = export_direct_x_leads_csv(payload.get("items") or [])
            return Response(
                content=csv_body,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="direct_x_leads.csv"'},
            )
        return payload

    @app.get("/api/leadgen/health-summary")
    def leadgen_health_summary_get(request: Request, limit: int = 50, query: str = ""):
        from app.hygiene import read_leadgen_health_summary

        return _call(
            lambda conn: read_leadgen_health_summary(
                conn, state_dir=_resolve_state_dir(), direct_x_limit=limit, query=query
            ),
            request.app.state.conn,
        )

    @app.post("/api/leadgen/batch-scrape")
    async def leadgen_batch_scrape_post(request: Request):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Ожидается объект JSON")

        try:
            targets = _normalize_batch_scrape_targets(payload.get("targets"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        mode = str(payload.get("mode") or "web").strip().lower()
        if mode not in ("web", "hybrid"):
            raise HTTPException(status_code=400, detail="mode должен быть 'web' или 'hybrid'")

        raw_limit = payload.get("limit", 50)
        if isinstance(raw_limit, bool):
            raise HTTPException(status_code=400, detail="limit должен быть целым числом")
        try:
            limit = max(5, min(200, int(raw_limit)))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="limit должен быть целым числом от 5 до 200") from exc

        auto_ingest = bool(payload.get("auto_ingest", False))
        custom_runner = getattr(request.app.state, "_batch_scrape_runner", None)
        if mode == "hybrid" and custom_runner is None:
            from leadgen.vps_autonomous_replenish import find_ro_scraper_sessions

            with locked_conn(request.app.state.conn):
                ro_sessions = find_ro_scraper_sessions(
                    request.app.state.conn,
                    allow_phone_checker_ro_fallback=True,
                )
            if not ro_sessions:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Режим hybrid недоступен: не найдена изолированная RO-сессия "
                        "(signals_ro* или phone_checker_2+). Использование боевых аккаунтов запрещено."
                    ),
                )

        jobs = getattr(request.app.state, "_batch_scrape_jobs", None)
        if not isinstance(jobs, list):
            jobs = []
            request.app.state._batch_scrape_jobs = jobs

        job_id = uuid.uuid4().hex[:12]
        job = {
            "job_id": job_id,
            "id": job_id,
            "status": "queued",
            "targets": targets,
            "mode": mode,
            "mode_used": mode,
            "limit": limit,
            "auto_ingest": auto_ingest,
            "created_at": utc_now(),
            "started_at": None,
            "finished_at": None,
            "leads_found": 0,
            "ingested_count": 0,
            "leads": [],
            "ingest_stats": None,
            "rule5_preview": None,
            "ro_session": None,
            "error": None,
        }
        jobs.append(job)
        if len(jobs) > _BATCH_SCRAPE_MAX_JOBS:
            del jobs[:-_BATCH_SCRAPE_MAX_JOBS]

        tasks = getattr(request.app.state, "_batch_scrape_tasks", None)
        if not isinstance(tasks, set):
            tasks = set()
            request.app.state._batch_scrape_tasks = tasks
        task = asyncio.create_task(_execute_batch_scrape_job(request.app, job))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

        return {"ok": True, "job_id": job_id, "status": job["status"], "job": job}

    @app.get("/api/leadgen/batch-scrape")
    def leadgen_batch_scrape_list(request: Request):
        jobs = list(getattr(request.app.state, "_batch_scrape_jobs", []) or [])
        items = list(reversed(jobs))
        return {"ok": True, "count": len(items), "jobs": items}

    @app.get("/api/leadgen/batch-scrape/{job_id}")
    def leadgen_batch_scrape_detail(job_id: str, request: Request):
        jobs = list(getattr(request.app.state, "_batch_scrape_jobs", []) or [])
        found = next((j for j in jobs if str(j.get("job_id")) == str(job_id)), None)
        if found is None:
            raise HTTPException(status_code=404, detail="Задача batch-сбора не найдена")
        return {"ok": True, "job": found, **found}

    @app.get("/api/leadgen/ofm-review")
    def leadgen_ofm_review_get(request: Request, limit: int = 100, query: str = ""):
        from app.hygiene import read_ofm_review_leads

        return read_ofm_review_leads(_resolve_state_dir(), limit=limit, query=query)

    @app.get("/api/leadgen/enrichment-budget")
    async def leadgen_enrichment_budget_get(
        request: Request,
        day: str | None = None,
        refresh: bool = False,
    ):
        from leadgen import budget_guard as budget_guard_mod

        raw_day = str(day or "").strip()
        if raw_day and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_day):
            raise HTTPException(
                status_code=400, detail="day должен быть в формате YYYY-MM-DD"
            )
        eff_day = raw_day or utc_today()
        snapshot = _call(
            _load_enrichment_budget_db_snapshot, request.app.state.conn, eff_day
        )
        treg_bal, monid_bal, used_cache = _try_cached_enrichment_balances(
            request.app.state, snapshot, refresh=bool(refresh)
        )
        if not used_cache:
            try:
                treg_bal, monid_bal = await asyncio.to_thread(
                    _call_fetch_live_balances, budget_guard_mod.fetch_live_balances
                )
            except Exception as exc:
                _runtime_logger.warning("Failed to fetch live balances: %s", exc)
                treg_bal, monid_bal = None, None
            if treg_bal is not None or monid_bal is not None:
                request.app.state._enrichment_balance_cache = {
                    "ts": time.monotonic(),
                    "treg": treg_bal,
                    "monid": monid_bal,
                }
        return _build_enrichment_budget_response(
            snapshot, treg_bal, monid_bal, cached=used_cache
        )

    @app.get("/api/leadgen/config")
    def leadgen_config_get(request: Request):
        conn = request.app.state.conn
        return {
            "ok": True,
            "config": _call(get_leadgen_config, conn),
            "status": _call(get_leadgen_status, conn),
        }

    @app.put("/api/leadgen/config")
    @app.post("/api/leadgen/config")
    async def leadgen_config_save(request: Request):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Некорректный JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Ожидается объект JSON")
        conn = request.app.state.conn
        saved = _call(save_leadgen_config, conn, payload)
        if bool(payload.get("sync_campaigns")):
            _call(sync_leadgen_campaigns, conn, saved)
        return {
            "ok": True,
            "config": saved,
            "status": _call(get_leadgen_status, conn),
        }

    @app.post("/api/leadgen/sync-campaigns")
    def leadgen_sync_campaigns(request: Request):
        return _call(sync_leadgen_campaigns, request.app.state.conn)

    @app.post("/api/leadgen/push-now")
    def leadgen_push_now(request: Request):
        return _call(push_discovered_now, request.app.state.conn)

    from app.crm_auth import register_auth_routes

    register_auth_routes(app, templates, asset_version_fn=_compute_static_asset_version)

    from app.mcp_server import register_mcp_routes

    register_mcp_routes(app)

    return app


_DEFAULT_APP: FastAPI | None = None


def get_app() -> FastAPI:
    """Create the default FastAPI instance lazily so importing app.main has no side effects."""
    global _DEFAULT_APP
    if _DEFAULT_APP is None:
        load_env_file()
        _DEFAULT_APP = create_app()
        globals()["app"] = _DEFAULT_APP
    return _DEFAULT_APP


def __getattr__(name: str):
    if name == "app":
        return get_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
