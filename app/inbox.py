import asyncio
from collections import deque
import hashlib
import html
import inspect
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import threading
import time
from urllib.parse import unquote, urlparse
import wave
import weakref

try:
    import certifi
except ImportError:  # pragma: no cover
    certifi = None

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None

from app.db import (
    INBOX_MEDIA_DIR,
    PERSONAL_HYGIENE_ERRORS,
    UNQUALIFIED_STATUS_ALIASES,
    _ensure_column,
    as_dict,
    clean_tg_username,
    clean_tg_username_lookup,
    get_table_columns,
    is_newer_dialog_snapshot_unbacked,
    is_recipient_contacted_outreach,
    is_vacancy_campaign_meta,
    is_waiting_our_answer,
    locked_conn,
    normalize_status,
    safe_int,
    sql_norm_tg_username_expr,
    status_to_airtable,
    utc_now,
)
from app.ai_inbox import (
    HOT_INTENTS,
    apply_intent_side_effects,
    classify_incoming_intent,
    compute_dialog_sla,
    ensure_ai_inbox_columns,
    is_dialog_ghosting_rescue,
    maybe_auto_transcribe_message,
)
from app.digest import (
    _check_lead_or_recipient_backing,
    _norm_ts,
    build_ineligible_peer_context,
    ensure_dialog_notify_columns,
    is_closed_lead_status,
    is_ineligible_reply_notify_peer,
)
from app.funnel_analytics import apply_read_outbox_update
from app.media_pipeline import (
    MediaPipelineError,
    compute_audio_waveform,
    probe_media_duration,
    transcode_video_note_mp4,
    transcode_voice_to_ogg_opus,
    transcribe_media_whisper,
)
from app.telegram_gateway import GatewayError, render_formatted_html
from app.tg_interactions import (
    _ensure_v7_schema,
    _find_dialog_message,
    _parse_reactions_json,
    cancel_snooze_on_incoming_reply,
    push_notification,
    set_message_pinned,
    soft_delete_message,
    toggle_message_reaction,
)

logger = logging.getLogger(__name__)
_PERSONAL_HYGIENE_ERRORS = PERSONAL_HYGIENE_ERRORS
_AUTO_STT_MEDIA_TYPES = ("voice", "video_note", "audio")
_MAX_AUTO_STT_MEDIA_BYTES = 10 * 1024 * 1024  # 10 MB


def _resolve_safe_inbox_media_file(raw_ref: str | os.PathLike | None) -> Path | None:
    """Safely resolve a local media_url or media_path inside INBOX_MEDIA_DIR."""
    if raw_ref is None:
        return None
    raw = str(raw_ref).strip()
    if not raw:
        return None
    if "?" in raw:
        raw = raw.split("?", 1)[0]
    if "#" in raw:
        raw = raw.split("#", 1)[0]
    raw = unquote(raw).strip()
    if not raw or "\x00" in raw or "://" in raw:
        return None

    try:
        media_root = Path(INBOX_MEDIA_DIR).resolve()
    except OSError:
        return None

    candidates: list[Path] = []
    if raw.startswith("/media/inbox/"):
        rel = raw[len("/media/inbox/"):].lstrip("/")
        if rel:
            candidates.append(media_root / rel)
    else:
        p = Path(raw)
        if p.is_absolute():
            candidates.append(p)
        else:
            norm_raw = raw.replace("\\", "/").lstrip("./")
            if norm_raw.startswith("data/inbox_media/"):
                rel = norm_raw[len("data/inbox_media/"):].lstrip("/")
                if rel:
                    candidates.append(media_root / rel)
            candidates.append(media_root / p)
            candidates.append(p)

    for cand in candidates:
        try:
            resolved = cand.resolve(strict=True)
        except OSError:
            continue
        if resolved == media_root:
            continue
        try:
            if not resolved.is_relative_to(media_root):
                continue
        except ValueError:
            continue
        if not resolved.is_file():
            continue
        try:
            size = resolved.stat().st_size
        except OSError:
            continue
        if 0 < size <= _MAX_AUTO_STT_MEDIA_BYTES:
            return resolved
    return None


def _resolve_inbound_stt_media(
    message: dict,
    fields: dict,
    *,
    dialog_id: int,
    tg_mid: int | None,
) -> tuple[bytes | None, str]:
    """Return (audio_bytes, filename) from media_bytes or safe local inbox_media file."""
    mtype = str(fields.get("media_type") or "").strip().lower()
    default_name = (
        "video_note.mp4"
        if mtype == "video_note"
        else ("audio.mp3" if mtype == "audio" else "voice.ogg")
    )
    explicit_name = str(fields.get("media_filename") or "").strip()

    raw_bytes = message.get("media_bytes")
    if isinstance(raw_bytes, (bytes, bytearray, memoryview)) and len(raw_bytes) > 0:
        data = bytes(raw_bytes)
        if len(data) <= _MAX_AUTO_STT_MEDIA_BYTES:
            return data, (explicit_name or default_name)

    local_file: Path | None = None
    for ref in (fields.get("media_url"), message.get("media_url"), message.get("media_path")):
        local_file = _resolve_safe_inbox_media_file(ref)
        if local_file is not None:
            break

    if local_file is None and tg_mid is not None:
        for ext in (".ogg", ".mp4", ".wav", ".mp3", ".webm", ".m4a"):
            cand = _resolve_safe_inbox_media_file(f"dlg{int(dialog_id)}_msg{int(tg_mid)}{ext}")
            if cand is not None:
                local_file = cand
                break

    if local_file is not None:
        try:
            data = local_file.read_bytes()
            if 0 < len(data) <= _MAX_AUTO_STT_MEDIA_BYTES:
                return data, (explicit_name or local_file.name or default_name)
        except OSError as exc:
            logger.debug("Failed reading inbound media file %s for auto-STT: %s", local_file, exc)

    return None, (explicit_name or default_name)


def _ensure_v7_message_columns(conn) -> None:
    try:
        qrow = conn.execute("PRAGMA query_only").fetchone()
        if qrow and int(qrow[0] or 0):
            return
    except sqlite3.Error:
        pass
    msg_cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    has_tables = len(
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('internal_notes','media_snippets','notifications','dialog_presence')"
        ).fetchall()
    ) >= 4
    if has_tables and {"transcript_text", "reactions_json", "deleted_at", "is_pinned", "media_meta_json", "scheduled_at", "forwarded_from"}.issubset(msg_cols):
        return
    try:
        _ensure_v7_schema(conn)
        _ensure_column(conn, "messages", "media_meta_json", "TEXT")
        _ensure_column(conn, "messages", "scheduled_at", "TEXT")
        _ensure_column(conn, "messages", "forwarded_from", "TEXT")
    except sqlite3.OperationalError as exc:
        if "readonly" in str(exc).lower():
            return
        raise


def _extract_media_meta_json(item: dict) -> str | None:
    meta = dict(item.get("media_meta")) if isinstance(item.get("media_meta"), dict) else {}
    if item.get("media_waveform") and "waveform" not in meta:
        meta["waveform"] = item["media_waveform"]
    if item.get("media_width") is not None and "width" not in meta:
        meta["width"] = item["media_width"]
    if item.get("media_height") is not None and "height" not in meta:
        meta["height"] = item["media_height"]
    if item.get("media_duration") is not None and "duration" not in meta:
        meta["duration"] = item["media_duration"]
    if item.get("media_filename") and "filename" not in meta:
        meta["filename"] = item["media_filename"]
    if item.get("media_mime") and "mime_type" not in meta:
        meta["mime_type"] = item["media_mime"]
    return json.dumps(meta, ensure_ascii=False) if meta else None


def _public_message(row) -> dict:
    d = as_dict(row) if not isinstance(row, dict) else dict(row)
    if not d.get("formatted_html") and d.get("text"):
        d["formatted_html"] = render_formatted_html(d["text"], d.get("entities_json"))
    elif d.get("formatted_html") is None:
        d["formatted_html"] = ""
    d["reactions"] = _parse_reactions_json(d.get("reactions_json"))
    d["is_pinned"] = bool(d.get("is_pinned"))
    raw_meta = d.get("media_meta_json")
    parsed_meta = None
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            cand = json.loads(raw_meta)
            if isinstance(cand, dict):
                parsed_meta = cand
        except Exception as exc:
            logger.debug("Invalid media_meta_json: %s", exc)
    elif isinstance(d.get("media_meta"), dict):
        parsed_meta = d["media_meta"]
    d["media_meta"] = parsed_meta
    if d.get("scheduled_at") and not d.get("schedule_date"):
        d["schedule_date"] = d["scheduled_at"]
    return d


def _clean_tg_username_display(raw: str | None) -> str | None:
    cleaned = clean_tg_username(raw)
    return cleaned or None


def _sql_norm_uname_expr(col: str) -> str:
    return sql_norm_tg_username_expr(col)


def _is_contacted_non_hygiene_failed_row(rr) -> bool:
    st = str(rr["status"] or "").strip().lower()
    if st != "failed":
        return False
    step_val = int(rr["current_step"] or 0)
    sent_val = str(rr["last_sent_at"] or "").strip()
    err_val = str(rr["error_text"] or "").strip()
    return step_val >= 1 and bool(sent_val) and err_val not in _PERSONAL_HYGIENE_ERRORS


def ensure_playable_voice_wav(
    raw_bytes: bytes | None,
    cache_key: str,
    text_hint: str = "",
) -> bytes | None:
    _ = text_hint
    raw = bytes(raw_bytes or b"")
    if len(raw) >= 44 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return raw

    playable_dir = INBOX_MEDIA_DIR / "playable"
    playable_dir.mkdir(parents=True, exist_ok=True)
    safe_key = re.sub(r"[^A-Za-z0-9_.-]", "_", str(cache_key or "voice"))[:80] or "voice"
    cached_wav = playable_dir / f"{safe_key}.wav"
    if cached_wav.exists() and cached_wav.is_file() and cached_wav.stat().st_size > 44:
        existing = cached_wav.read_bytes()
        if existing[:4] == b"RIFF":
            return existing

    if not raw:
        return None

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
            if Path(cand).exists():
                ffmpeg_bin = cand
                break
    if not ffmpeg_bin:
        return None

    nonce = f"{os.getpid()}_{time.monotonic_ns()}"
    src_path = playable_dir / f".tmp_{safe_key}_{nonce}.input"
    tmp_wav = playable_dir / f".tmp_{safe_key}_{nonce}.wav"
    try:
        src_path.write_bytes(raw)
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(src_path),
                "-ar",
                "24000",
                "-ac",
                "1",
                "-f",
                "wav",
                str(tmp_wav),
            ],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and tmp_wav.exists() and tmp_wav.stat().st_size > 44:
            wav_data = tmp_wav.read_bytes()
            if wav_data[:4] == b"RIFF":
                os.replace(tmp_wav, cached_wav)
                return wav_data
    except Exception:
        pass
    finally:
        src_path.unlink(missing_ok=True)
        tmp_wav.unlink(missing_ok=True)

    return None


def _media_preview_label(
    media_type: str | None,
    text: str | None,
    filename: str | None = None,
) -> str:
    if text is not None and str(text).strip():
        return str(text)[:120]
    mt = str(media_type or "").strip().lower()
    if mt == "voice":
        return "🎤 Голосовое сообщение"
    if mt == "video_note":
        return "🔵 Видеосообщение"
    if mt == "photo":
        return "📷 Фото"
    if mt == "video":
        return "🎬 Видео"
    if mt == "audio":
        return "🎵 Аудио"
    if mt == "document":
        return f"📎 {filename}"[:120] if filename else "📎 Файл"
    return "" if text is None else str(text)[:120]


def _is_synthetic_peer_id(peer_id) -> bool:
    try:
        return 900000 <= int(peer_id or 0) < 1000000
    except (TypeError, ValueError):
        return False


def _ensure_lead_events_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lead_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            title TEXT NOT NULL,
            meta_json TEXT,
            created_at TEXT NOT NULL
        )
        """
    )


def _is_duplicate_reply_received_event(conn, lead_id: int, meta: dict) -> bool:
    moved = bool(meta.get("old_status") != meta.get("new_status") and meta.get("new_status") == "talking")
    mid = meta.get("telegram_message_id")
    dlg_id = meta.get("dialog_id")

    if mid is not None:
        recent_rows = conn.execute(
            """
            SELECT meta_json FROM lead_events
            WHERE lead_id = ? AND event_type = 'reply_received'
            ORDER BY id DESC
            LIMIT 20
            """,
            (int(lead_id),),
        ).fetchall()
        for rr in recent_rows:
            if not rr["meta_json"]:
                continue
            try:
                prev = json.loads(rr["meta_json"])
            except Exception:
                continue
            if prev.get("telegram_message_id") == int(mid) and (
                dlg_id is None or prev.get("dialog_id") in (None, int(dlg_id))
            ):
                return True

    if moved:
        return False

    latest = conn.execute(
        """
        SELECT event_type, meta_json FROM lead_events
        WHERE lead_id = ?
          AND event_type IN ('reply_received', 'outreach_sent', 'outreach_completed')
        ORDER BY id DESC
        LIMIT 1
        """,
        (int(lead_id),),
    ).fetchone()
    if latest is None or latest["event_type"] != "reply_received":
        return False
    prev = {}
    if latest["meta_json"]:
        try:
            prev = json.loads(latest["meta_json"])
        except Exception:
            prev = {}
    same_dialog = dlg_id is not None and prev.get("dialog_id") == int(dlg_id)
    same_peer = (
        meta.get("peer_id") is not None
        and prev.get("peer_id") == meta.get("peer_id")
        and prev.get("account_id") == meta.get("account_id")
    )
    if not (same_dialog or same_peer):
        return False

    cur_out_row_id = int(meta.get("last_out_msg_row_id") or 0)
    prev_out_row_id = int(prev.get("last_out_msg_row_id") or 0)
    if cur_out_row_id > prev_out_row_id:
        return False

    src = meta.get("source")
    if src == "cache_messages":
        return True

    read_max_id = int(meta.get("dialog_read_inbox_max_id") or 0)
    read_at = _norm_ts(meta.get("dialog_last_read_at"))
    in_ts = _norm_ts(meta.get("incoming_sent_at"))
    is_already_read_msg = False
    if mid is not None and read_max_id > 0:
        is_already_read_msg = int(mid) <= read_max_id
    elif read_at and in_ts:
        is_already_read_msg = in_ts <= read_at
    if is_already_read_msg:
        return True

    cur_turn = meta.get("turn_seq")
    prev_turn = prev.get("turn_seq")
    if cur_turn is not None and prev_turn is not None and cur_turn != prev_turn:
        return False

    if cur_turn is not None and prev_turn is not None and cur_turn == prev_turn:
        return True

    if src in ("sync_inbox", "remember_dialogs"):
        return True
    if _norm_ts(meta.get("incoming_sent_at")) == _norm_ts(prev.get("incoming_sent_at")):
        return True
    return False


def _record_lead_event_safe(
    conn,
    lead_id: int,
    event_type: str,
    title: str,
    meta: dict | None = None,
    now: str | None = None,
) -> None:
    if not lead_id:
        return
    ts = now or utc_now()
    meta_str = json.dumps(meta, ensure_ascii=False) if isinstance(meta, dict) else None
    try:
        _ensure_lead_events_table(conn)
        if event_type == "reply_received" and isinstance(meta, dict):
            if _is_duplicate_reply_received_event(conn, int(lead_id), meta):
                return
        conn.execute(
            """
            INSERT INTO lead_events (lead_id, event_type, title, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (int(lead_id), str(event_type), str(title), meta_str, ts),
        )
    except Exception:
        pass


def _account_provider(conn, account_id: int, *, require_exists: bool = False) -> str:
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        if require_exists:
            raise LookupError("account")
        return "telegram"
    data = as_dict(row)
    prov = (data.get("provider") or "telegram").strip().lower()
    return prov if prov in ("telegram", "whatsapp") else "telegram"


def _extract_dialog_phone(item: dict, peer_id: int | None, provider: str) -> str | None:
    raw = (item.get("phone") or "").strip()
    if raw:
        digits = re.sub(r"\D", "", raw)
        if digits and len(digits) >= 7:
            if provider == "whatsapp":
                return f"+{digits[-15:]}"
            return raw if raw.startswith("+") else f"+{digits[-15:]}"
        return raw
    if provider == "whatsapp" and peer_id is not None:
        peer_str = str(peer_id).strip()
        if peer_str.isdigit() and 7 <= len(peer_str) <= 15 and not peer_str.startswith("900"):
            return f"+{peer_str}"
    return None


def _public(row) -> dict:
    data = as_dict(row)
    provider = data.get("provider") or "telegram"
    phone = data.get("phone")
    if not phone and provider == "whatsapp":
        peer_str = str(data.get("peer_id") or "").strip()
        if peer_str.isdigit() and 7 <= len(peer_str) <= 15 and not peer_str.startswith("900"):
            phone = f"+{peer_str}"
    resolved_lead_id = (
        data["lead_id"]
        if data.get("lead_id") is not None
        else data.get("resolved_lead_id")
    )
    out = {
        "id": data["id"],
        "dialog_id": data["id"],
        "account_id": data["account_id"],
        "telegram_user_id": data["peer_id"],
        "username": data["username"],
        "name": data["title"] or "",
        "phone": phone,
        "provider": provider,
        "peer_type": data["peer_type"],
        "unread_count": data["unread_count"],
        "muted": data["muted"],
        "is_group": data["is_group"],
        "is_bot": int(data.get("is_bot") or 0),
        "is_pinned_chat": int(data.get("is_pinned_chat") or 0),
        "archived": int(data.get("archived") or 0),
        "last_message_at": data["last_message_at"],
        "last_message_preview": data["last_message_preview"],
        "last_from_peer": data["last_from_peer"],
        "read_outbox_max_id": int(data.get("read_outbox_max_id") or 0),
        "last_message_is_read": bool(data.get("last_message_is_read")) if "last_message_is_read" in data else False,
        "lead_id": resolved_lead_id,
        "avatar_url": f"/api/dialogs/{data['id']}/avatar",
    }
    if data.get("folder_id") is not None:
        out["folder_id"] = data["folder_id"]
    if data.get("folder_name") is not None:
        out["folder_name"] = data["folder_name"]
    if data.get("video_status") is not None:
        out["video_status"] = data["video_status"]
    if data.get("videos_sent_at") is not None:
        out["videos_sent_at"] = data["videos_sent_at"]
    if data.get("snooze_until") is not None:
        out["snooze_until"] = data["snooze_until"]
    if data.get("who_is_summary") is not None:
        out["who_is_summary"] = data["who_is_summary"]
    if "account_phone" in data:
        out["account_phone"] = data["account_phone"]
    if "account_name" in data:
        out["account_name"] = data["account_name"]
    if "account_username" in data:
        out["account_username"] = clean_tg_username(data["account_username"]) or None
    if "lead_status" in data and data["lead_status"] is not None:
        out["lead_status"] = data["lead_status"]
    out["ai_intent"] = data.get("ai_intent") or None
    if data.get("ai_intent_confidence") is not None:
        out["ai_intent_confidence"] = data["ai_intent_confidence"]
    if data.get("ooo_return_date") is not None:
        out["ooo_return_date"] = data["ooo_return_date"]
    out["sla_level"] = data.get("sla_level") or "none"
    out["sla_wait_minutes"] = data.get("sla_wait_minutes")
    out["is_ghosting_rescue"] = bool(data.get("is_ghosting_rescue"))
    out["is_waiting_our_answer"] = is_waiting_our_answer(
        out["last_from_peer"], out.get("lead_status")
    )
    return out


_FAKE_VACANCY_BAIT_RE = re.compile(
    r"(?:никакой\s+вакансии\s+не\s+было|клепаем\s+фейки|trackly_official_bot)",
    re.IGNORECASE,
)


def _incoming_sniper_quarantine_reason(
    conn,
    *,
    name: str = "",
    company: str = "",
    niche: str = "",
    note: str = "",
    description: str = "",
    url: str = "",
    lead_source: str = "",
    preview: str = "",
) -> str:
    if preview and _FAKE_VACANCY_BAIT_RE.search(preview):
        return "фейк-вакансия / спам-приманка в ответе"
    try:
        from app.hygiene import sniper_lead_violation_reason
        from app.leadgen_settings import get_leadgen_config

        vac_enabled = bool((get_leadgen_config(conn).get("vacancies") or {}).get("enabled", False))
    except Exception:
        from app.hygiene import sniper_lead_violation_reason

        vac_enabled = False
    return sniper_lead_violation_reason(
        name=name,
        company=company,
        niche=niche,
        note=note,
        description=description,
        url=url,
        lead_source=lead_source,
        vacancies_enabled=vac_enabled,
    )


def stop_outreach_on_reply(
    conn,
    account_id: int | None = None,
    peer_id: int | None = None,
    username: str | None = None,
    phone: str | None = None,
    lead_id: int | None = None,
    preview: str | None = None,
    force_event: bool = False,
    min_sent_at: str | None = None,
    opener=None,
    notify: bool = True,
    incoming_unread: bool | None = None,
    telegram_message_id: int | None = None,
    incoming_sent_at: str | None = None,
    source: str | None = None,
    is_bot: bool = False,
    direction: str = "in",
) -> int:
    if str(direction or "").strip().lower() != "in":
        return 0
    now = utc_now()
    clean_min_sent = str(min_sent_at).strip() if min_sent_at else None
    clean_user = _clean_tg_username_display(username)
    lookup_user = clean_tg_username_lookup(username)
    clean_phone = str(phone).strip() if phone else None
    phone_digits = re.sub(r"\D", "", clean_phone or "")
    norm_e164_digits = phone_digits[-15:] if (phone_digits and len(phone_digits) >= 7) else ""
    phone_variants = set()
    if clean_phone:
        phone_variants.add(clean_phone)
    if norm_e164_digits:
        phone_variants.add(phone_digits)
        phone_variants.add(f"+{phone_digits}")
        phone_variants.add(norm_e164_digits)
        phone_variants.add(f"+{norm_e164_digits}")
    phone_peer_id = int(norm_e164_digits) if norm_e164_digits else None
    clean_peer_id = int(peer_id) if peer_id is not None else phone_peer_id
    clean_lead_id = int(lead_id) if lead_id is not None else None

    ineligible_peer, _ = is_ineligible_reply_notify_peer(
        conn,
        peer_id=clean_peer_id,
        username=clean_user,
        phone=clean_phone,
        account_id=account_id,
        is_bot=bool(is_bot),
    )
    if ineligible_peer:
        return 0

    if not any((clean_lead_id, clean_peer_id, clean_user, phone_variants)):
        return 0

    ensure_dialog_notify_columns(conn)

    sql_phone_digits_expr = (
        "substr(replace(replace(replace(replace(replace(phone, '+', ''), ' ', ''), '-', ''), '(', ''), ')', ''), -15)"
    )

    # Find matching leads first so we can also match campaign_recipients by lead_id
    lead_clauses = []
    lead_params: list = []
    if clean_lead_id is not None:
        lead_clauses.append("id = ?")
        lead_params.append(clean_lead_id)
    if clean_peer_id is not None:
        lead_clauses.append("telegram_user_id = ?")
        lead_params.append(clean_peer_id)
    if lookup_user:
        lead_clauses.append(f"(username IS NOT NULL AND {_sql_norm_uname_expr('username')} = ?)")
        lead_params.append(lookup_user)
    if phone_variants:
        ph_v = ",".join("?" for _ in phone_variants)
        lead_clauses.append(f"(phone IS NOT NULL AND phone IN ({ph_v}))")
        lead_params.extend(sorted(phone_variants))
    if norm_e164_digits:
        lead_clauses.append(f"(phone IS NOT NULL AND {sql_phone_digits_expr} = ?)")
        lead_params.append(norm_e164_digits)

    matched_lead_ids: set[int] = set()
    prev_lead_statuses: dict[int, str] = {}
    prev_lead_airtable_statuses: dict[int, str] = {}
    if clean_lead_id is not None:
        matched_lead_ids.add(clean_lead_id)

    if lead_clauses:
        lead_rows = conn.execute(
            f"SELECT id, status, airtable_status FROM leads WHERE {' OR '.join(lead_clauses)}",
            lead_params,
        ).fetchall()
        for lr in lead_rows:
            lid = int(lr["id"])
            matched_lead_ids.add(lid)
            prev_lead_statuses[lid] = str(lr["status"] or "")
            prev_lead_airtable_statuses[lid] = str(lr["airtable_status"] or "")

    # Also find matching campaign_recipients
    rec_clauses = []
    rec_params: list = []
    if matched_lead_ids:
        ph = ",".join("?" for _ in matched_lead_ids)
        rec_clauses.append(f"lead_id IN ({ph})")
        rec_params.extend(sorted(matched_lead_ids))
    if clean_peer_id is not None:
        rec_clauses.append("telegram_user_id = ?")
        rec_params.append(clean_peer_id)
    if lookup_user:
        rec_clauses.append(f"(username IS NOT NULL AND {_sql_norm_uname_expr('username')} = ?)")
        rec_params.append(lookup_user)
    if phone_variants:
        ph_v = ",".join("?" for _ in phone_variants)
        rec_clauses.append(f"(phone IS NOT NULL AND phone IN ({ph_v}))")
        rec_params.extend(sorted(phone_variants))
    if norm_e164_digits:
        rec_clauses.append(f"(phone IS NOT NULL AND {sql_phone_digits_expr} = ?)")
        rec_params.append(norm_e164_digits)

    stopped_count = 0
    stopped_campaign_ids: set[int] = set()
    candidate_account_ids: list[int] = []
    candidate_usernames: list[str] = []
    candidate_names: list[str] = []
    candidate_phones: list[str] = []
    all_rec_rows = []
    contacted_rec_rows = []
    had_active_recs = False
    has_contacted_recipient = False
    has_any_recipient = False

    if rec_clauses:
        all_rec_rows = conn.execute(
            f"""
            SELECT id, campaign_id, lead_id, status, current_step, last_sent_at, error_text,
                   sent_account_id, assigned_account_id, telegram_user_id,
                   username, name, phone, company, note, website, category, their_angle
            FROM campaign_recipients
            WHERE {' OR '.join(rec_clauses)}
            """,
            rec_params,
        ).fetchall()
        has_any_recipient = len(all_rec_rows) > 0
        contacted_rec_rows = [
            rr
            for rr in all_rec_rows
            if is_recipient_contacted_outreach(
                rr["status"], rr["current_step"], rr["last_sent_at"], rr["error_text"]
            )
        ]
        has_contacted_recipient = len(contacted_rec_rows) > 0
        for rr in all_rec_rows:
            if rr["lead_id"]:
                lid_existing = int(rr["lead_id"])
                matched_lead_ids.add(lid_existing)
                if lid_existing not in prev_lead_statuses:
                    lrow_ex = conn.execute(
                        "SELECT status, airtable_status FROM leads WHERE id = ?",
                        (lid_existing,),
                    ).fetchone()
                    if lrow_ex is not None:
                        prev_lead_statuses[lid_existing] = str(lrow_ex["status"] or "")
                        prev_lead_airtable_statuses[lid_existing] = str(
                            lrow_ex["airtable_status"] or ""
                        )
            if rr["username"]:
                u = str(rr["username"]).strip().lstrip("@")
                if u and u not in candidate_usernames:
                    candidate_usernames.append(u)
            if rr["name"]:
                n = str(rr["name"]).strip()
                if n and n not in candidate_names:
                    candidate_names.append(n)
            if rr["phone"]:
                p = str(rr["phone"]).strip()
                if p and p not in candidate_phones:
                    candidate_phones.append(p)
            for cand_acc in (rr["sent_account_id"], rr["assigned_account_id"]):
                if cand_acc is not None:
                    aid = int(cand_acc)
                    if aid not in candidate_account_ids:
                        candidate_account_ids.append(aid)

        # Stop in_progress/completed/contacted non-hygiene failed always; stop pending ONLY when already backed by an open/known DB lead or contacted recipient.
        active_rec_rows = [
            rr
            for rr in all_rec_rows
            if (
                str(rr["status"] or "").lower() != "replied"
                and is_recipient_contacted_outreach(
                    rr["status"], rr["current_step"], rr["last_sent_at"], rr["error_text"]
                )
            )
            or (
                str(rr["status"] or "").lower() == "pending"
                and (bool(matched_lead_ids) or has_contacted_recipient)
            )
        ]
        had_active_recs = len(active_rec_rows) > 0
        if clean_min_sent:
            norm_min = _norm_ts(clean_min_sent)
            active_rec_rows = [
                rr
                for rr in active_rec_rows
                if not rr["last_sent_at"] or _norm_ts(str(rr["last_sent_at"])) <= norm_min
            ]
        for rr in active_rec_rows:
            if rr["lead_id"]:
                lid = int(rr["lead_id"])
                matched_lead_ids.add(lid)
                if lid not in prev_lead_statuses:
                    lrow = conn.execute(
                        "SELECT status, airtable_status FROM leads WHERE id = ?",
                        (lid,),
                    ).fetchone()
                    if lrow is not None:
                        prev_lead_statuses[lid] = str(lrow["status"] or "")
                        prev_lead_airtable_statuses[lid] = str(lrow["airtable_status"] or "")
            if rr["campaign_id"]:
                stopped_campaign_ids.add(int(rr["campaign_id"]))
            conn.execute(
                """
                UPDATE campaign_recipients
                SET status = 'replied', updated_at = ?
                WHERE id = ?
                """,
                (now, int(rr["id"])),
            )
            stopped_count += 1

    dlg_row = None
    if account_id is not None and clean_peer_id is not None:
        dlg_row = conn.execute(
            "SELECT * FROM dialogs WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?",
            (int(account_id), int(clean_peer_id)),
        ).fetchone()
    elif clean_peer_id is not None:
        dlg_row = conn.execute(
            "SELECT * FROM dialogs WHERE peer_type = 'user' AND peer_id = ? ORDER BY last_message_at DESC LIMIT 1",
            (int(clean_peer_id),),
        ).fetchone()
    elif lookup_user:
        dlg_row = conn.execute(
            f"SELECT * FROM dialogs WHERE peer_type = 'user' AND {_sql_norm_uname_expr('username')} = ? ORDER BY last_message_at DESC LIMIT 1",
            (lookup_user,),
        ).fetchone()
    elif matched_lead_ids:
        ph_lids = ",".join("?" for _ in matched_lead_ids)
        dlg_row = conn.execute(
            f"SELECT * FROM dialogs WHERE peer_type = 'user' AND lead_id IN ({ph_lids}) ORDER BY last_message_at DESC LIMIT 1",
            sorted(matched_lead_ids),
        ).fetchone()

    if clean_min_sent and had_active_recs and stopped_count == 0 and not force_event:
        return 0

    if has_contacted_recipient and not matched_lead_ids and contacted_rec_rows:
        first_rec = contacted_rec_rows[0]
        auto_acc_id = (
            int(account_id)
            if account_id is not None
            else (
                candidate_account_ids[0]
                if candidate_account_ids
                else (int(dlg_row["account_id"]) if dlg_row and dlg_row["account_id"] is not None else None)
            )
        )
        auto_tg_id = (
            clean_peer_id
            if clean_peer_id is not None
            else (int(first_rec["telegram_user_id"]) if first_rec["telegram_user_id"] is not None else None)
        )
        auto_user = clean_user or (candidate_usernames[0] if candidate_usernames else None)
        if not auto_user and dlg_row and dlg_row["username"]:
            auto_user = str(dlg_row["username"]).strip().lstrip("@") or None
        auto_phone = clean_phone or (candidate_phones[0] if candidate_phones else None)
        if not auto_phone and dlg_row and dlg_row["phone"]:
            auto_phone = str(dlg_row["phone"]).strip() or None
        auto_company = str(first_rec["company"] or "").strip() or None
        auto_note = (
            str(first_rec["note"] or "").strip()
            or str(first_rec["their_angle"] or "").strip()
            or None
        )
        auto_url = str(first_rec["website"] or "").strip() or None
        if auto_url and not re.match(r"^https?://", auto_url, flags=re.IGNORECASE):
            auto_url = f"https://{auto_url}"
        auto_niche = str(first_rec["category"] or "").strip() or None
        auto_name = candidate_names[0] if candidate_names else None
        if not auto_name and dlg_row and dlg_row["title"]:
            auto_name = str(dlg_row["title"]).strip() or None
        if not auto_name:
            auto_name = auto_company or auto_user or auto_phone or (f"id:{auto_tg_id}" if auto_tg_id else "Контакт")
        auto_dlg_id = int(dlg_row["id"]) if dlg_row is not None else None
        quarantine_reason = _incoming_sniper_quarantine_reason(
            conn,
            name=auto_name or "",
            company=auto_company or "",
            niche=auto_niche or "",
            note=auto_note or "",
            description=auto_company or "",
            url=auto_url or "",
            preview=str(preview or ""),
        )
        if quarantine_reason:
            auto_status = "lost"
            auto_airtable_status = "Cancelled"
            auto_next_step = f"Авто-карантин Sniper ICP: {quarantine_reason}"
        else:
            auto_status = "talking"
            auto_airtable_status = "In conversation"
            auto_next_step = "Клиент ответил — цепочка остановлена, ответьте вручную"
        auto_provider = (
            str(dlg_row["provider"]).strip().lower()
            if (dlg_row is not None and "provider" in dlg_row.keys() and dlg_row["provider"])
            else (
                _account_provider(conn, auto_acc_id)
                if auto_acc_id is not None
                else "telegram"
            )
        )
        if auto_provider not in ("telegram", "whatsapp"):
            auto_provider = "telegram"
        try:
            cur_lead = conn.execute(
                """
                INSERT INTO leads (
                    account_id, telegram_user_id, username, name, phone,
                    status, airtable_status, company, description, niche, url,
                    note, next_step, dialog_id, provider, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    auto_acc_id,
                    auto_tg_id,
                    auto_user,
                    auto_name,
                    auto_phone,
                    auto_status,
                    auto_airtable_status,
                    auto_company,
                    auto_company,
                    auto_niche,
                    auto_url,
                    auto_note,
                    auto_next_step,
                    auto_dlg_id,
                    auto_provider,
                    now,
                    now,
                ),
            )
            new_lid = int(cur_lead.lastrowid)
            matched_lead_ids.add(new_lid)
            prev_lead_statuses[new_lid] = auto_status
            if quarantine_reason:
                prev_lead_airtable_statuses[new_lid] = auto_airtable_status
        except sqlite3.IntegrityError:
            if auto_tg_id is not None:
                ex_row = conn.execute(
                    "SELECT id, status, airtable_status FROM leads WHERE telegram_user_id = ? ORDER BY id LIMIT 1",
                    (auto_tg_id,),
                ).fetchone()
                if ex_row is not None:
                    ex_lid = int(ex_row["id"])
                    matched_lead_ids.add(ex_lid)
                    prev_lead_statuses[ex_lid] = str(ex_row["status"] or "")
                    prev_lead_airtable_statuses[ex_lid] = str(ex_row["airtable_status"] or "")

    effective_incoming_sent_at = (
        str(incoming_sent_at).strip()
        if incoming_sent_at
        else (
            str(dlg_row["last_message_at"]).strip()
            if dlg_row is not None and dlg_row["last_message_at"]
            else clean_min_sent
        )
    )

    any_lead_status_moved = False
    if matched_lead_ids:
        if preview and _FAKE_VACANCY_BAIT_RE.search(str(preview)):
            ph_bait = ",".join("?" for _ in matched_lead_ids)
            bait_status_excl = frozenset({"won", "on_hold", "call_scheduled"}) | UNQUALIFIED_STATUS_ALIASES
            bait_at_excl = (
                frozenset({"signed", "on hold", "call scheduled"}) | UNQUALIFIED_STATUS_ALIASES
            )
            bait_status_sql = ", ".join(f"'{s}'" for s in sorted(bait_status_excl))
            bait_at_sql = ", ".join(f"'{s}'" for s in sorted(bait_at_excl))
            conn.execute(
                f"""
                UPDATE leads
                SET status = 'lost',
                    airtable_status = 'Cancelled',
                    next_step = 'Авто-карантин Sniper ICP: фейк-вакансия / спам-приманка в ответе',
                    updated_at = ?
                WHERE id IN ({ph_bait})
                  AND lower(coalesce(status, '')) NOT IN ({bait_status_sql})
                  AND lower(coalesce(airtable_status, '')) NOT IN ({bait_at_sql})
                """,
                [now, *sorted(matched_lead_ids)],
            )
            for lid in matched_lead_ids:
                if (
                    str(prev_lead_statuses.get(lid) or "").strip().lower() not in bait_status_excl
                    and str(prev_lead_airtable_statuses.get(lid) or "").strip().lower()
                    not in bait_at_excl
                ):
                    prev_lead_statuses[lid] = "lost"
                    prev_lead_airtable_statuses[lid] = "Cancelled"
        primary_lid = sorted(matched_lead_ids)[0]
        if has_any_recipient and all_rec_rows:
            rec_ids = [int(r["id"]) for r in all_rec_rows]
            ph_recs = ",".join("?" for _ in rec_ids)
            conn.execute(
                f"""
                UPDATE campaign_recipients
                SET lead_id = COALESCE(lead_id, ?),
                    updated_at = ?
                WHERE id IN ({ph_recs})
                """,
                [primary_lid, now, *rec_ids],
            )
        if dlg_row is not None:
            conn.execute(
                """
                UPDATE dialogs
                SET lead_id = COALESCE(lead_id, ?)
                WHERE id = ?
                """,
                (primary_lid, int(dlg_row["id"])),
            )
        if account_id is not None and clean_peer_id is not None:
            conn.execute(
                """
                UPDATE dialogs
                SET lead_id = COALESCE(lead_id, ?)
                WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
                """,
                (primary_lid, int(account_id), int(clean_peer_id)),
            )

        backfill_dlg_id = int(dlg_row["id"]) if dlg_row is not None else None
        ph = ",".join("?" for _ in matched_lead_ids)
        open_at_excl = (
            frozenset({"signed", "cancelled", "canceled", "closed won", "closed lost"})
            | UNQUALIFIED_STATUS_ALIASES
        )
        open_at_sql = ", ".join(f"'{s}'" for s in sorted(open_at_excl))
        open_at_guard = f"lower(coalesce(airtable_status, '')) NOT IN ({open_at_sql})"
        open_st_excl = frozenset({"won", "lost"}) | UNQUALIFIED_STATUS_ALIASES
        open_st_sql = ", ".join(f"'{s}'" for s in sorted(open_st_excl))
        conn.execute(
            f"""
            UPDATE leads
            SET status = CASE WHEN status IN ('new', 'waiting') AND {open_at_guard} THEN 'talking' ELSE status END,
                airtable_status = CASE WHEN status IN ('new', 'waiting') AND {open_at_guard} THEN 'In conversation' ELSE airtable_status END,
                next_step = CASE
                    WHEN status IN ('new', 'waiting') AND {open_at_guard}
                    THEN 'Клиент ответил — цепочка остановлена, ответьте вручную'
                    WHEN lower(coalesce(status, '')) NOT IN ({open_st_sql}) AND {open_at_guard}
                    THEN COALESCE(next_step, 'Клиент ответил — цепочка остановлена, ответьте вручную')
                    ELSE next_step
                END,
                dialog_id = COALESCE(dialog_id, ?),
                updated_at = ?
            WHERE id IN ({ph})
            """,
            [backfill_dlg_id, now, *sorted(matched_lead_ids)],
        )

        latest_out_row_id = 0
        if dlg_row is not None:
            out_row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_out_id FROM messages WHERE dialog_id = ? AND direction = 'out'",
                (int(dlg_row["id"]),),
            ).fetchone()
            latest_out_row_id = int(out_row["max_out_id"] or 0) if out_row is not None else 0

        for lid in sorted(matched_lead_ids):
            old_status = prev_lead_statuses.get(lid)
            old_at = prev_lead_airtable_statuses.get(lid)
            status_moved = old_status in ("new", "waiting") and not is_closed_lead_status(
                old_status, old_at
            )
            if status_moved:
                any_lead_status_moved = True
            if stopped_count > 0 or status_moved or force_event:
                snippet = f": «{str(preview).strip()[:80]}»" if preview and str(preview).strip() else ""
                if stopped_count > 0:
                    title = f"Получен ответ от клиента{snippet} — рассылка остановлена, стадия «Разговор»"
                elif status_moved:
                    title = f"Получен ответ от клиента{snippet} — сделка переведена в «Разговор»"
                else:
                    title = f"Входящее сообщение от клиента{snippet}"
                _record_lead_event_safe(
                    conn,
                    lead_id=lid,
                    event_type="reply_received",
                    title=title,
                    meta={
                        "account_id": account_id,
                        "peer_id": clean_peer_id,
                        "username": clean_user,
                        "stopped_recipients": stopped_count,
                        "campaign_ids": sorted(stopped_campaign_ids),
                        "old_status": old_status,
                        "new_status": "talking" if status_moved else old_status,
                        "preview": str(preview)[:120] if preview else None,
                        "dialog_id": int(dlg_row["id"]) if dlg_row and dlg_row["id"] is not None else None,
                        "telegram_message_id": (
                            int(telegram_message_id) if telegram_message_id is not None else None
                        ),
                        "incoming_sent_at": _norm_ts(effective_incoming_sent_at) or None,
                        "turn_seq": int(dlg_row["reply_turn_seq"] or 0) if dlg_row is not None else None,
                        "last_out_msg_row_id": latest_out_row_id if dlg_row is not None else None,
                        "dialog_last_read_at": (
                            (_norm_ts(dlg_row["last_read_at"]) or None) if dlg_row is not None else None
                        ),
                        "dialog_read_inbox_max_id": (
                            int(dlg_row["read_inbox_max_id"] or 0) if dlg_row is not None else None
                        ),
                        "source": source,
                    },
                    now=now,
                )

        from app.outreach import global_stop_all_channels_for_lead

        for lid in sorted(matched_lead_ids):
            if is_closed_lead_status(
                prev_lead_statuses.get(lid),
                prev_lead_airtable_statuses.get(lid),
                won_only=True,
            ):
                continue
            try:
                gs_res = global_stop_all_channels_for_lead(
                    conn,
                    lid,
                    reason="tg_reply",
                    source_channel="telegram",
                    min_sent_at=clean_min_sent,
                    clear_snooze=(source != "apply_incoming"),
                )
                stopped_count += int(gs_res.get("stopped_recipients") or 0)
            except Exception:
                pass

    has_won_lead = any(
        is_closed_lead_status(
            prev_lead_statuses.get(lid), prev_lead_airtable_statuses.get(lid), won_only=True
        )
        for lid in matched_lead_ids
    )
    has_unqualified_lead = any(
        str(prev_lead_statuses.get(lid) or "").strip().lower() in UNQUALIFIED_STATUS_ALIASES
        or str(prev_lead_airtable_statuses.get(lid) or "").strip().lower()
        in UNQUALIFIED_STATUS_ALIASES
        for lid in matched_lead_ids
    )
    has_open_lead = any(
        not is_closed_lead_status(
            prev_lead_statuses.get(lid), prev_lead_airtable_statuses.get(lid)
        )
        for lid in matched_lead_ids
    )
    all_matched_closed = bool(matched_lead_ids) and all(
        is_closed_lead_status(
            prev_lead_statuses.get(lid), prev_lead_airtable_statuses.get(lid)
        )
        for lid in matched_lead_ids
    )
    base_notify_trigger = (not has_won_lead and not has_unqualified_lead and not all_matched_closed) and (
        stopped_count > 0
        or any_lead_status_moved
        or (
            force_event
            and (has_open_lead or (has_contacted_recipient and not matched_lead_ids))
        )
    )
    should_notify_colleague = bool(notify) and base_notify_trigger
    allow_read_flag = bool(
        force_event
        and source is None
        and incoming_unread is None
        and (
            dlg_row is None
            or (
                not dlg_row["last_read_at"]
                and int(dlg_row["read_inbox_max_id"] or 0) == 0
            )
        )
    )
    if should_notify_colleague and incoming_unread is False:
        should_notify_colleague = False
    if should_notify_colleague and dlg_row is not None:
        if int(dlg_row["last_from_peer"] or 0) == 0:
            should_notify_colleague = False
        else:
            latest_msg = conn.execute(
                """
                SELECT direction, sent_at, telegram_message_id FROM messages
                WHERE dialog_id = ?
                ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC,
                         COALESCE(telegram_message_id, 0) DESC,
                         id DESC
                LIMIT 1
                """,
                (int(dlg_row["id"]),),
            ).fetchone()
            if latest_msg is not None and str(latest_msg["direction"]) == "out":
                out_mid = latest_msg["telegram_message_id"]
                if telegram_message_id is not None and out_mid is not None:
                    if int(telegram_message_id) <= int(out_mid):
                        should_notify_colleague = False
                else:
                    out_ts = _norm_ts(latest_msg["sent_at"])
                    in_ts = _norm_ts(effective_incoming_sent_at)
                    if not (in_ts and out_ts and in_ts > out_ts):
                        should_notify_colleague = False
        if should_notify_colleague and not allow_read_flag:
            if int(dlg_row["unread_count"] or 0) == 0:
                should_notify_colleague = False
            elif dlg_row["last_read_at"]:
                read_ts = _norm_ts(dlg_row["last_read_at"])
                in_ts = _norm_ts(effective_incoming_sent_at)
                if telegram_message_id is None and (not in_ts or in_ts <= read_ts):
                    should_notify_colleague = False

    if should_notify_colleague:
        try:
            from app.digest import send_lead_reply_notification

            lrow_disp = None
            if matched_lead_ids:
                lrow_disp = conn.execute(
                    "SELECT username, name, phone, account_id FROM leads WHERE id = ?",
                    (sorted(matched_lead_ids)[0],),
                ).fetchone()
                if lrow_disp is not None and account_id is None and lrow_disp["account_id"] is not None:
                    aid = int(lrow_disp["account_id"])
                    if aid not in candidate_account_ids:
                        candidate_account_ids.append(aid)

            lead_username = clean_user
            if not lead_username and candidate_usernames:
                lead_username = candidate_usernames[0]
            if not lead_username and dlg_row and dlg_row["username"]:
                lead_username = str(dlg_row["username"]).strip().lstrip("@")
            if not lead_username and lrow_disp is not None:
                lu = str(lrow_disp["username"] or "").strip().lstrip("@")
                if lu:
                    lead_username = lu

            if lead_username:
                lead_display = f"@{lead_username}"
            else:
                lead_name = ""
                if candidate_names:
                    lead_name = candidate_names[0]
                elif dlg_row and dlg_row["title"]:
                    lead_name = str(dlg_row["title"]).strip()
                elif lrow_disp and lrow_disp["name"]:
                    lead_name = str(lrow_disp["name"]).strip()

                if lead_name:
                    lead_display = lead_name
                else:
                    lead_phone = clean_phone
                    if not lead_phone and candidate_phones:
                        lead_phone = candidate_phones[0]
                    elif not lead_phone and dlg_row and dlg_row["phone"]:
                        lead_phone = str(dlg_row["phone"]).strip()
                    elif not lead_phone and lrow_disp and lrow_disp["phone"]:
                        lead_phone = str(lrow_disp["phone"]).strip()

                    lead_display = (
                        lead_phone
                        or (f"id:{clean_peer_id}" if clean_peer_id else "unknown")
                    )

            resolved_acc_id = (
                int(account_id)
                if account_id is not None
                else (
                    candidate_account_ids[0]
                    if candidate_account_ids
                    else (int(dlg_row["account_id"]) if dlg_row and dlg_row["account_id"] is not None else None)
                )
            )
            acc_display = "unknown"
            if resolved_acc_id is not None:
                arow = conn.execute(
                    "SELECT telegram_username, telegram_name, phone FROM accounts WHERE id = ?",
                    (resolved_acc_id,),
                ).fetchone()
                if arow is not None:
                    au = str(arow["telegram_username"] or "").strip().lstrip("@")
                    if au:
                        acc_display = f"@{au}"
                    elif arow["telegram_name"]:
                        acc_display = str(arow["telegram_name"]).strip()
                    elif arow["phone"]:
                        acc_display = str(arow["phone"]).strip()
                    else:
                        acc_display = f"#{resolved_acc_id}"
            send_lead_reply_notification(
                conn,
                lead_handle=lead_display,
                account_handle=acc_display,
                preview=preview if os.getenv("BOT_INCLUDE_PREVIEW") == "1" else None,
                dialog_id=int(dlg_row["id"]) if dlg_row and dlg_row["id"] is not None else None,
                lead_id=sorted(matched_lead_ids)[0] if matched_lead_ids else lead_id,
                account_id=resolved_acc_id,
                peer_id=clean_peer_id,
                phone=clean_phone or (dlg_row["phone"] if dlg_row is not None else None),
                direction=direction,
                opener=opener,
                incoming_sent_at=effective_incoming_sent_at,
                telegram_message_id=int(telegram_message_id) if telegram_message_id is not None else None,
                allow_read=allow_read_flag,
            )
        except Exception:
            pass

    return stopped_count



def _resolve_private_peer_id(item: dict) -> int | None:
    peer_id = item.get("telegram_user_id")
    if peer_id is None and item.get("phone"):
        digits = re.sub(r"\D", "", str(item["phone"]))
        if len(digits) >= 7:
            peer_id = int(digits[-15:])
    return int(peer_id) if peer_id is not None else None


def _pick_newer_ts(ts_a: str | None, ts_b: str | None) -> str | None:
    if not ts_a:
        return ts_b
    if not ts_b:
        return ts_a
    return ts_a if _norm_ts(ts_a) >= _norm_ts(ts_b) else ts_b


def _advance_dialog_read_state(
    conn,
    dlg_row,
    now: str,
    *,
    max_id: int | None = None,
    force_bump_turn: bool = False,
):
    ensure_dialog_notify_columns(conn)
    did = int(dlg_row["id"])
    prev_unread = int(dlg_row["unread_count"] or 0)
    prev_max_id = int(dlg_row["read_inbox_max_id"] or 0)
    prev_read_at = str(dlg_row["last_read_at"] or "").strip() or None

    if max_id is not None:
        in_row = conn.execute(
            """
            SELECT MAX(COALESCE(telegram_message_id, 0)) AS max_mid,
                   (SELECT sent_at FROM messages
                    WHERE dialog_id = ? AND direction = 'in' AND COALESCE(telegram_message_id, 0) <= ?
                    ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC, COALESCE(telegram_message_id, 0) DESC, id DESC
                    LIMIT 1) AS latest_sent_at
            FROM messages
            WHERE dialog_id = ? AND direction = 'in' AND COALESCE(telegram_message_id, 0) <= ?
            """,
            (did, int(max_id), did, int(max_id)),
        ).fetchone()
        eff_max_id = max(prev_max_id, int(max_id))
        msg_ts = str(in_row["latest_sent_at"]).strip() if in_row and in_row["latest_sent_at"] else None
    else:
        in_row = conn.execute(
            """
            SELECT MAX(COALESCE(telegram_message_id, 0)) AS max_mid,
                   (SELECT sent_at FROM messages
                    WHERE dialog_id = ?
                    ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC, COALESCE(telegram_message_id, 0) DESC, id DESC
                    LIMIT 1) AS latest_sent_at
            FROM messages
            WHERE dialog_id = ? AND direction = 'in'
            """,
            (did, did),
        ).fetchone()
        max_in_mid = int(in_row["max_mid"] or 0) if in_row and in_row["max_mid"] is not None else 0
        eff_max_id = max(prev_max_id, max_in_mid)
        msg_ts = str(in_row["latest_sent_at"]).strip() if in_row and in_row["latest_sent_at"] else None

    dlg_last_ts = str(dlg_row["last_message_at"]).strip() if dlg_row["last_message_at"] else None
    candidate_ts = _pick_newer_ts(msg_ts, dlg_last_ts)
    eff_read_at = _pick_newer_ts(prev_read_at, candidate_ts) or now

    changed = (
        force_bump_turn
        or prev_unread > 0
        or eff_max_id > prev_max_id
        or _norm_ts(eff_read_at) > _norm_ts(prev_read_at)
    )
    turn_delta = 1 if changed else 0
    conn.execute(
        """
        UPDATE dialogs
        SET unread_count = 0,
            read_inbox_max_id = ?,
            last_read_at = ?,
            reply_turn_seq = COALESCE(reply_turn_seq, 0) + ?,
            updated_at = ?
        WHERE id = ?
        """,
        (eff_max_id, eff_read_at, turn_delta, now, did),
    )
    return conn.execute("SELECT * FROM dialogs WHERE id = ?", (did,)).fetchone()


def _mark_dialog_replied_out(
    conn,
    dialog_id: int,
    sent_at: str,
    preview: str,
    now: str,
) -> None:
    ensure_dialog_notify_columns(conn)
    row = conn.execute(
        "SELECT id, last_read_at, read_inbox_max_id FROM dialogs WHERE id = ?",
        (int(dialog_id),),
    ).fetchone()
    latest_in = conn.execute(
        """
        SELECT MAX(COALESCE(telegram_message_id, 0)) AS max_mid
        FROM messages
        WHERE dialog_id = ? AND direction = 'in'
        """,
        (int(dialog_id),),
    ).fetchone()
    max_mid = int(latest_in["max_mid"] or 0) if latest_in is not None else 0
    prev_max_mid = int(row["read_inbox_max_id"] or 0) if row is not None else 0
    eff_max_mid = max(prev_max_mid, max_mid)
    prev_read = str(row["last_read_at"] or "").strip() if (row is not None and row["last_read_at"]) else None
    eff_read_at = _pick_newer_ts(prev_read, sent_at) or now
    conn.execute(
        """
        UPDATE dialogs
        SET last_message_at = ?,
            last_message_preview = ?,
            last_from_peer = 0,
            unread_count = 0,
            last_read_at = ?,
            read_inbox_max_id = ?,
            reply_turn_seq = COALESCE(reply_turn_seq, 0) + 1,
            updated_at = ?
        WHERE id = ?
        """,
        (sent_at, preview, eff_read_at, eff_max_mid, now, int(dialog_id)),
    )


def _upsert_snapshot_dialog(
    conn,
    account_id: int,
    person: dict,
    acc_provider: str | None,
    now: str,
    *,
    opener=None,
    source: str,
    notify: bool = True,
) -> dict | None:
    peer_id = _resolve_private_peer_id(person)
    if peer_id is None:
        return None
    title = (person.get("name") or "").strip()
    username = person.get("username")
    if username is not None:
        username = str(username).strip().lstrip("@") or None
    provider = str(person.get("provider") or acc_provider or "telegram").strip().lower()
    phone = _extract_dialog_phone(person, int(peer_id), provider)
    unread = person.get("unread_count") if "unread_count" in person else None
    if unread is not None:
        unread = max(0, int(unread))
    preview = person.get("last_message_preview")
    if preview is not None:
        preview = str(preview)[:120]
    sent_at = person.get("last_message_at")
    if sent_at is not None:
        sent_at = str(sent_at)
    last_from = person.get("last_from_peer") if "last_from_peer" in person else None
    if last_from is not None:
        last_from = 1 if last_from else 0
    read_in_max = (
        int(person["read_inbox_max_id"])
        if person.get("read_inbox_max_id") is not None
        else None
    )

    prev_dlg = conn.execute(
        """
        SELECT * FROM dialogs
        WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
        """,
        (account_id, int(peer_id)),
    ).fetchone()

    effective_unread = unread
    effective_last_from = last_from
    effective_sent_at = sent_at
    effective_preview = preview
    new_last_read_at = str(prev_dlg["last_read_at"]).strip() if (prev_dlg and prev_dlg["last_read_at"]) else None
    new_read_max_id = int(prev_dlg["read_inbox_max_id"] or 0) if prev_dlg else 0
    if read_in_max is not None and read_in_max > new_read_max_id:
        new_read_max_id = read_in_max
    turn_delta = 0

    if prev_dlg is not None:
        prev_ts = _norm_ts(prev_dlg["last_message_at"])
        new_ts = _norm_ts(sent_at)
        prev_read_ts = _norm_ts(new_last_read_at)
        is_stale_ts = bool(prev_ts and new_ts and new_ts < prev_ts)

        if is_stale_ts:
            effective_sent_at = None
            effective_preview = None
            effective_last_from = None
            effective_unread = None
        else:
            if (
                int(prev_dlg["last_from_peer"] or 0) == 0
                and last_from == 1
                and (not new_ts or (prev_ts and new_ts <= prev_ts))
            ):
                # Manager already replied at/after this snapshot timestamp
                effective_last_from = 0
                effective_unread = 0

            if unread == 0:
                ref_ts = sent_at or (
                    str(prev_dlg["last_message_at"]).strip() if prev_dlg["last_message_at"] else None
                )
                if ref_ts:
                    new_last_read_at = _pick_newer_ts(new_last_read_at, ref_ts)
                if int(prev_dlg["unread_count"] or 0) > 0:
                    turn_delta = 1
            elif unread is not None and unread > 0:
                if (
                    int(prev_dlg["unread_count"] or 0) == 0
                    and prev_read_ts
                    and (not new_ts or new_ts <= prev_read_ts)
                ):
                    # Local read watermark already covers this snapshot timestamp
                    effective_unread = 0
    else:
        if unread == 0 and sent_at:
            new_last_read_at = sent_at

    snap_is_bot = 1 if person.get("is_bot") else 0
    conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, phone, provider,
            is_group, is_bot, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, last_read_at, read_inbox_max_id, reply_turn_seq,
            created_at, updated_at
        ) VALUES (?, 'user', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 0, ?, ?, 0, ?, ?)
        ON CONFLICT(account_id, peer_type, peer_id) DO UPDATE SET
            username = COALESCE(excluded.username, dialogs.username),
            title = CASE WHEN excluded.title != '' THEN excluded.title ELSE dialogs.title END,
            phone = COALESCE(excluded.phone, dialogs.phone),
            provider = COALESCE(excluded.provider, dialogs.provider),
            is_bot = MAX(COALESCE(dialogs.is_bot, 0), excluded.is_bot),
            unread_count = COALESCE(?, dialogs.unread_count),
            last_message_at = COALESCE(?, dialogs.last_message_at),
            last_message_preview = COALESCE(?, dialogs.last_message_preview),
            last_from_peer = COALESCE(?, dialogs.last_from_peer),
            last_read_at = COALESCE(?, dialogs.last_read_at),
            read_inbox_max_id = MAX(COALESCE(dialogs.read_inbox_max_id, 0), ?),
            reply_turn_seq = COALESCE(dialogs.reply_turn_seq, 0) + ?,
            updated_at = excluded.updated_at
        """,
        (
            account_id,
            int(peer_id),
            username,
            title,
            phone,
            provider,
            snap_is_bot,
            0 if effective_unread is None else effective_unread,
            effective_sent_at,
            effective_preview,
            0 if effective_last_from is None else effective_last_from,
            new_last_read_at,
            new_read_max_id,
            now,
            now,
            effective_unread,
            effective_sent_at,
            effective_preview,
            effective_last_from,
            new_last_read_at,
            new_read_max_id,
            turn_delta,
        ),
    )
    row = conn.execute(
        """
        SELECT * FROM dialogs
        WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
        """,
        (account_id, int(peer_id)),
    ).fetchone()
    if row and int(row["last_from_peer"] or 0) == 1:
        has_explicit_unread = unread is not None and int(row["unread_count"] or 0) > 0
        row_is_bot = bool(snap_is_bot or ("is_bot" in row.keys() and row["is_bot"]))
        snap_sent_at = sent_at or (str(row["last_message_at"]) if row["last_message_at"] else None)
        snap_mid = (
            int(person["telegram_message_id"])
            if person.get("telegram_message_id") is not None
            else (
                int(person["last_message_id"])
                if person.get("last_message_id") is not None
                else None
            )
        )
        is_new_incoming_snap = bool(
            has_explicit_unread
            and (
                prev_dlg is None
                or int(prev_dlg["last_from_peer"] or 0) == 0
                or (
                    sent_at
                    and (
                        not prev_dlg["last_message_at"]
                        or _norm_ts(sent_at) > _norm_ts(prev_dlg["last_message_at"])
                    )
                )
            )
        )
        stop_outreach_on_reply(
            conn,
            account_id=account_id,
            peer_id=int(row["peer_id"]),
            username=row["username"],
            phone=row["phone"],
            lead_id=row["lead_id"],
            preview=row["last_message_preview"],
            force_event=is_new_incoming_snap,
            min_sent_at=snap_sent_at,
            opener=opener,
            notify=bool(notify and has_explicit_unread),
            incoming_unread=has_explicit_unread,
            telegram_message_id=snap_mid,
            incoming_sent_at=snap_sent_at,
            source=source,
            is_bot=row_is_bot,
            direction="in",
        )
        row = conn.execute(
            "SELECT * FROM dialogs WHERE id = ?",
            (row["id"],),
        ).fetchone()
    return _load_dialog_public(conn, int(row["id"])) if row is not None else None


def remember_dialogs(conn, account_id: int, people: list, opener=None) -> list:
    ensure_dialog_notify_columns(conn)
    acc_provider = _account_provider(conn, account_id)
    now = utc_now()
    saved = []
    for person in people:
        item = _upsert_snapshot_dialog(
            conn,
            account_id,
            person,
            acc_provider,
            now,
            opener=opener,
            source="remember_dialogs",
        )
        if item is not None:
            saved.append(item)
    conn.commit()
    return saved


def _prepare_message_fields(conn, account_id: int, message: dict, now: str) -> dict:
    peer_id = _resolve_private_peer_id(message)
    if peer_id is None:
        raise ValueError("Это не личный диалог")
    acc_provider = _account_provider(conn, account_id, require_exists=True)
    provider = str(message.get("provider") or acc_provider or "telegram").strip().lower()
    phone = _extract_dialog_phone(message, int(peer_id), provider)
    title = (message.get("name") or "").strip()
    username = message.get("username")
    if username is not None:
        username = str(username).strip().lstrip("@") or None
    text = message.get("text")
    media_url = message.get("media_url")
    media_type = message.get("media_type")
    media_mime = message.get("media_mime")
    media_filename = message.get("media_filename")
    media_duration = (
        int(message["media_duration"])
        if message.get("media_duration") is not None
        else None
    )
    raw_entities = (
        message.get("entities")
        if "entities" in message
        else message.get("entities_json")
    )
    if isinstance(raw_entities, list):
        entities_json = json.dumps(raw_entities, ensure_ascii=False) if raw_entities else None
    elif isinstance(raw_entities, str):
        entities_json = raw_entities.strip() or None
    else:
        entities_json = None
    formatted_html = message.get("formatted_html")
    if not formatted_html:
        formatted_html = render_formatted_html(
            text,
            raw_entities if isinstance(raw_entities, (list, str)) else entities_json,
        )
    edited_at = message.get("edited_at")
    is_edit = bool(message.get("is_edit"))
    reply_to_mid = (
        int(message["reply_to_telegram_message_id"])
        if message.get("reply_to_telegram_message_id")
        else None
    )
    preview = _media_preview_label(media_type, text, media_filename)
    explicit_sent_at = message.get("sent_at")
    sent_at = str(explicit_sent_at or now)
    mid = int(message["telegram_message_id"]) if message.get("telegram_message_id") is not None else None
    media_meta_json = _extract_media_meta_json(message)
    forwarded_from = str(message.get("forwarded_from") or "").strip() or None
    scheduled_at = str(message.get("scheduled_at") or message.get("schedule_date") or "").strip() or None
    return {
        "peer_id": int(peer_id),
        "provider": provider,
        "phone": phone,
        "title": title,
        "username": username,
        "text": text,
        "media_url": media_url,
        "media_type": media_type,
        "media_mime": media_mime,
        "media_filename": media_filename,
        "media_duration": media_duration,
        "media_meta_json": media_meta_json,
        "forwarded_from": forwarded_from,
        "scheduled_at": scheduled_at,
        "entities_json": entities_json,
        "formatted_html": formatted_html,
        "edited_at": edited_at,
        "is_edit": is_edit,
        "reply_to_mid": reply_to_mid,
        "preview": preview,
        "has_explicit_sent_at": explicit_sent_at is not None and str(explicit_sent_at).strip() != "",
        "sent_at": sent_at,
        "mid": mid,
        "external_message_id": str(message.get("external_message_id") or "").strip() or None,
        "is_bot": bool(message.get("is_bot")),
    }


def _upsert_dialog_message_row(conn, dialog_id: int, direction: str, fields: dict, now: str) -> None:
    mid = fields.get("mid")
    if mid is None:
        preview = fields.get("preview")
        if preview is None and (fields.get("text") is not None or fields.get("media_type") is not None):
            preview = _media_preview_label(
                fields.get("media_type"),
                fields.get("text"),
                fields.get("media_filename"),
            )
        clean_preview = str(preview or "")[:120]
        if clean_preview:
            sent_at = str(fields.get("sent_at") or now)
            dlg = conn.execute(
                "SELECT last_message_at FROM dialogs WHERE id = ?",
                (int(dialog_id),),
            ).fetchone()
            if dlg is not None:
                prev_ts = _norm_ts(dlg["last_message_at"])
                new_ts = _norm_ts(sent_at)
                if not prev_ts or not new_ts or new_ts >= prev_ts:
                    conn.execute(
                        """
                        UPDATE dialogs
                        SET last_message_preview = ?,
                            last_message_at = COALESCE(last_message_at, ?),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (clean_preview, sent_at, now, int(dialog_id)),
                    )
        return
    _ensure_v7_message_columns(conn)
    body = None if fields["text"] is None else str(fields["text"])
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, external_message_id, direction, text, media_url,
            media_type, media_mime, media_filename, media_duration, media_meta_json,
            forwarded_from, scheduled_at,
            entities_json, formatted_html, edited_at,
            sent_at, reply_to_telegram_message_id, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dialog_id, telegram_message_id) DO UPDATE SET
            external_message_id = COALESCE(excluded.external_message_id, messages.external_message_id),
            direction = excluded.direction,
            text = excluded.text,
            formatted_html = excluded.formatted_html,
            entities_json = excluded.entities_json,
            edited_at = COALESCE(excluded.edited_at, messages.edited_at),
            media_type = COALESCE(excluded.media_type, messages.media_type),
            media_url = COALESCE(excluded.media_url, messages.media_url),
            media_mime = COALESCE(excluded.media_mime, messages.media_mime),
            media_duration = COALESCE(excluded.media_duration, messages.media_duration),
            media_filename = COALESCE(excluded.media_filename, messages.media_filename),
            media_meta_json = COALESCE(excluded.media_meta_json, messages.media_meta_json),
            forwarded_from = COALESCE(excluded.forwarded_from, messages.forwarded_from),
            scheduled_at = COALESCE(excluded.scheduled_at, messages.scheduled_at),
            sent_at = excluded.sent_at,
            updated_at = excluded.updated_at
        """,
        (
            int(dialog_id),
            int(mid),
            fields.get("external_message_id"),
            direction,
            body,
            fields["media_url"],
            fields["media_type"],
            fields["media_mime"],
            fields["media_filename"],
            fields["media_duration"],
            fields.get("media_meta_json"),
            fields.get("forwarded_from"),
            fields.get("scheduled_at"),
            fields["entities_json"],
            fields["formatted_html"],
            fields["edited_at"],
            fields["sent_at"],
            fields["reply_to_mid"],
            now,
            now,
        ),
    )


def apply_incoming(conn, account_id: int, message: dict, opener=None) -> dict:
    if not isinstance(message, dict) or message.get("is_group"):
        raise ValueError("Это не личный диалог")
    if (message.get("peer_type") or "user") != "user":
        raise ValueError("Это не личный диалог")
    if (message.get("direction") or "in") != "in":
        raise ValueError("Нужно входящее")
    now = utc_now()
    fields = _prepare_message_fields(conn, account_id, message, now)
    ensure_dialog_notify_columns(conn)
    ensure_ai_inbox_columns(conn)

    peer_id = fields["peer_id"]
    is_edit = fields["is_edit"]
    mid = fields["mid"]
    sent_at = fields["sent_at"]

    prev_dlg = conn.execute(
        """
        SELECT * FROM dialogs
        WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
        """,
        (account_id, peer_id),
    ).fetchone()

    existing_msg = None
    ext_mid = fields.get("external_message_id")
    if prev_dlg is not None and mid is not None:
        existing_msg = conn.execute(
            """
            SELECT * FROM messages
            WHERE dialog_id = ? AND telegram_message_id = ?
            """,
            (int(prev_dlg["id"]), int(mid)),
        ).fetchone()
    if existing_msg is None and prev_dlg is not None and ext_mid:
        existing_msg = conn.execute(
            """
            SELECT * FROM messages
            WHERE dialog_id = ? AND external_message_id = ?
            """,
            (int(prev_dlg["id"]), ext_mid),
        ).fetchone()
        if existing_msg is not None and existing_msg["telegram_message_id"] is not None:
            mid = int(existing_msg["telegram_message_id"])
            fields = {**fields, "mid": mid}

    # Idempotent redelivery guard for non-edit events
    if not is_edit and existing_msg is not None:
        return _public(prev_dlg)

    if is_edit and existing_msg is not None and not fields["has_explicit_sent_at"]:
        if existing_msg["sent_at"]:
            sent_at = str(existing_msg["sent_at"])
            fields = {**fields, "sent_at": sent_at}

    latest_msg = None
    if prev_dlg is not None:
        latest_msg = conn.execute(
            """
            SELECT id, telegram_message_id, direction, sent_at FROM messages
            WHERE dialog_id = ?
            ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC,
                     COALESCE(telegram_message_id, 0) DESC,
                     id DESC
            LIMIT 1
            """,
            (int(prev_dlg["id"]),),
        ).fetchone()

    if is_edit and prev_dlg is not None:
        try:
            _upsert_dialog_message_row(conn, int(prev_dlg["id"]), "in", fields, now)
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ValueError("Не удалось записать входящее") from exc

        # Edit must NOT clobber newer or outgoing dialog state, and NEVER increments unread or notifies
        has_newer_out = (
            int(prev_dlg["last_from_peer"] or 0) == 0
            or (latest_msg is not None and str(latest_msg["direction"]) == "out")
        )
        has_newer_msg = bool(
            (prev_dlg["last_message_at"] and _norm_ts(prev_dlg["last_message_at"]) > _norm_ts(sent_at))
            or (
                latest_msg is not None
                and mid is not None
                and latest_msg["telegram_message_id"] is not None
                and int(latest_msg["telegram_message_id"]) != int(mid)
                and _norm_ts(latest_msg["sent_at"]) >= _norm_ts(sent_at)
            )
        )
        if not has_newer_out and not has_newer_msg:
            conn.execute(
                """
                UPDATE dialogs
                SET username = COALESCE(?, username),
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    phone = COALESCE(?, phone),
                    last_message_preview = CASE WHEN ? != '' THEN ? ELSE last_message_preview END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    fields["username"],
                    fields["title"],
                    fields["title"],
                    fields["phone"],
                    fields["preview"],
                    fields["preview"],
                    now,
                    int(prev_dlg["id"]),
                ),
            )
        row = conn.execute("SELECT * FROM dialogs WHERE id = ?", (int(prev_dlg["id"]),)).fetchone()
        conn.commit()
        return _load_dialog_public(conn, int(row["id"]))

    prev_read_max_id = int(prev_dlg["read_inbox_max_id"] or 0) if prev_dlg is not None else 0
    is_already_read_mid = bool(mid is not None and prev_read_max_id > 0 and int(mid) <= prev_read_max_id)
    has_newer_mid = bool(
        mid is not None
        and latest_msg is not None
        and latest_msg["telegram_message_id"] is not None
        and int(latest_msg["telegram_message_id"]) > int(mid)
    )
    is_strictly_newer_mid = bool(
        mid is not None
        and latest_msg is not None
        and latest_msg["telegram_message_id"] is not None
        and int(mid) > int(latest_msg["telegram_message_id"])
        and int(mid) > prev_read_max_id
    )
    is_stale_backfill = bool(
        prev_dlg is not None
        and prev_dlg["last_message_at"]
        and _norm_ts(sent_at) < _norm_ts(prev_dlg["last_message_at"])
        and (has_newer_mid or not is_strictly_newer_mid)
    )
    was_already_unread_turn = is_edit or bool(
        prev_dlg is not None
        and int(prev_dlg["last_from_peer"] or 0) == 1
        and int(prev_dlg["unread_count"] or 0) > 0
    )

    if prev_dlg is not None and is_stale_backfill:
        row = prev_dlg
    else:
        unread_inc = 0 if (is_edit or is_already_read_mid) else 1
        is_bot_int = 1 if fields.get("is_bot") else 0
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title, phone, provider,
                is_group, is_bot, unread_count, last_message_at, last_message_preview,
                last_from_peer, muted, created_at, updated_at
            ) VALUES (?, 'user', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, 0, ?, ?)
            ON CONFLICT(account_id, peer_type, peer_id) DO UPDATE SET
                username = COALESCE(excluded.username, dialogs.username),
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE dialogs.title END,
                phone = COALESCE(excluded.phone, dialogs.phone),
                provider = COALESCE(excluded.provider, dialogs.provider),
                is_bot = MAX(COALESCE(dialogs.is_bot, 0), excluded.is_bot),
                unread_count = dialogs.unread_count + ?,
                last_message_at = excluded.last_message_at,
                last_message_preview = CASE WHEN excluded.last_message_preview != '' THEN excluded.last_message_preview ELSE dialogs.last_message_preview END,
                last_from_peer = 1,
                updated_at = excluded.updated_at
            """,
            (
                account_id,
                peer_id,
                fields["username"],
                fields["title"],
                fields["phone"],
                fields["provider"],
                is_bot_int,
                unread_inc,
                sent_at,
                fields["preview"],
                now,
                now,
                unread_inc,
            ),
        )
        row = conn.execute(
            """
            SELECT * FROM dialogs
            WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
            """,
            (account_id, peer_id),
        ).fetchone()

    try:
        _upsert_dialog_message_row(conn, int(row["id"]), "in", fields, now)
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise ValueError("Не удалось записать входящее") from exc

    if not is_edit:
        should_notify = not is_already_read_mid and not is_stale_backfill
        row_is_bot = bool(fields.get("is_bot") or (row is not None and "is_bot" in row.keys() and row["is_bot"]))
        stop_outreach_on_reply(
            conn,
            account_id=account_id,
            peer_id=int(row["peer_id"]),
            username=row["username"],
            phone=row["phone"],
            lead_id=row["lead_id"],
            preview=fields["preview"],
            force_event=not was_already_unread_turn and not is_already_read_mid and not is_stale_backfill,
            opener=opener,
            notify=should_notify,
            incoming_unread=not is_already_read_mid,
            telegram_message_id=mid,
            incoming_sent_at=sent_at,
            source="apply_incoming",
            is_bot=row_is_bot,
            direction="in",
        )
        row = conn.execute(
            "SELECT * FROM dialogs WHERE id = ?",
            (row["id"],),
        ).fetchone()
        if row is not None and not is_stale_backfill:
            try:
                snooze_res = cancel_snooze_on_incoming_reply(conn, int(row["id"]))
            except Exception as exc:
                logger.debug("cancel_snooze_on_incoming_reply skipped: %s", exc)
                snooze_res = {"cancelled_count": 0}
            # Fallback snooze clear when lead matched by normalized username/phone without telegram_user_id
            try:
                extra_clauses: list[str] = []
                extra_params: list = []
                if row["lead_id"] is not None:
                    extra_clauses.append("id = ?")
                    extra_params.append(int(row["lead_id"]))
                norm_u = clean_tg_username_lookup(row["username"])
                if norm_u:
                    extra_clauses.append(
                        f"(username IS NOT NULL AND {_sql_norm_uname_expr('username')} = ?)"
                    )
                    extra_params.append(norm_u)
                if extra_clauses:
                    cur_snz = conn.execute(
                        f"""
                        UPDATE leads
                        SET snooze_until = NULL, updated_at = ?
                        WHERE ({' OR '.join(extra_clauses)})
                          AND snooze_until IS NOT NULL
                          AND COALESCE(snooze_cancel_on_reply, 1) = 1
                        """,
                        [now, *extra_params],
                    )
                    if cur_snz.rowcount:
                        snooze_res = {
                            **snooze_res,
                            "cancelled_count": int(snooze_res.get("cancelled_count") or 0) + int(cur_snz.rowcount),
                        }
            except Exception as exc:
                logger.debug("fallback snooze clear skipped in apply_incoming: %s", exc)

            # Wave C AI Intent Triage & side effects (strictly for direction='in' real DB leads)
            if not row_is_bot:
                try:
                    inelig_ai, _ = is_ineligible_reply_notify_peer(
                        conn,
                        peer_id=int(row["peer_id"]),
                        username=row["username"],
                        phone=row["phone"],
                        account_id=account_id,
                        is_bot=row_is_bot,
                    )
                    if not inelig_ai:
                        backed_ai, _ = _check_lead_or_recipient_backing(
                            conn,
                            lead_id=row["lead_id"],
                            peer_id=int(row["peer_id"]),
                            username=row["username"],
                            phone=row["phone"],
                            require_backing=True,
                        )
                        if backed_ai:
                            incoming_text = str(fields.get("text") or "").strip()
                            if not incoming_text and message.get("transcript_text"):
                                incoming_text = str(message.get("transcript_text") or "").strip()
                            if incoming_text:
                                intent_res = classify_incoming_intent(incoming_text)
                                apply_intent_side_effects(
                                    conn,
                                    int(row["id"]),
                                    intent_res,
                                    now_iso=now,
                                    commit=False,
                                )
                            elif (
                                str(fields.get("media_type") or "").strip().lower() in _AUTO_STT_MEDIA_TYPES
                                and mid is not None
                            ):
                                stt_bytes, stt_filename = _resolve_inbound_stt_media(
                                    message,
                                    fields,
                                    dialog_id=int(row["id"]),
                                    tg_mid=int(mid),
                                )
                                if stt_bytes:
                                    msg_db_row = conn.execute(
                                        """
                                        SELECT id FROM messages
                                        WHERE dialog_id = ? AND telegram_message_id = ?
                                        LIMIT 1
                                        """,
                                        (int(row["id"]), int(mid)),
                                    ).fetchone()
                                    target_msg_id = (
                                        int(msg_db_row["id"])
                                        if msg_db_row is not None
                                        else int(mid)
                                    )
                                    maybe_auto_transcribe_message(
                                        conn,
                                        int(row["id"]),
                                        target_msg_id,
                                        stt_bytes,
                                        filename=stt_filename,
                                    )
                except Exception as exc:
                    logger.debug("Wave C AI intent triage skipped in apply_incoming: %s", exc)

            if should_notify and not row_is_bot:
                inelig_peer, _ = is_ineligible_reply_notify_peer(
                    conn,
                    peer_id=int(row["peer_id"]),
                    username=row["username"],
                    phone=row["phone"],
                    account_id=account_id,
                    is_bot=row_is_bot,
                )
                cancelled_cnt = int(snooze_res.get("cancelled_count") or 0)
                lead_is_closed = False
                matched_lrows = []
                l_clauses: list[str] = []
                l_params: list = []
                if row["lead_id"] is not None:
                    l_clauses.append("id = ?")
                    l_params.append(int(row["lead_id"]))
                if row["peer_id"] is not None:
                    l_clauses.append("telegram_user_id = ?")
                    l_params.append(int(row["peer_id"]))
                clean_u_in = clean_tg_username_lookup(row["username"])
                if clean_u_in:
                    l_clauses.append(
                        f"(username IS NOT NULL AND {sql_norm_tg_username_expr('username')} = ?)"
                    )
                    l_params.append(clean_u_in)
                p_digits_in = re.sub(r"\D", "", str(row["phone"] or ""))
                if len(p_digits_in) >= 7:
                    sql_phone_expr_in = (
                        "substr(replace(replace(replace(replace(replace(phone, '+', ''), ' ', ''), '-', ''), '(', ''), ')', ''), -15)"
                    )
                    l_clauses.append(f"(phone IS NOT NULL AND {sql_phone_expr_in} = ?)")
                    l_params.append(p_digits_in[-15:])
                if l_clauses:
                    matched_lrows = conn.execute(
                        f"SELECT id, status, airtable_status FROM leads WHERE {' OR '.join(l_clauses)}",
                        l_params,
                    ).fetchall()
                if matched_lrows:
                    has_unq_dup = any(
                        str(lr["status"] or "").strip().lower() in UNQUALIFIED_STATUS_ALIASES
                        or str(lr["airtable_status"] or "").strip().lower()
                        in UNQUALIFIED_STATUS_ALIASES
                        for lr in matched_lrows
                    )
                    all_closed_dup = all(
                        is_closed_lead_status(lr["status"], lr["airtable_status"])
                        for lr in matched_lrows
                    )
                    if has_unq_dup or all_closed_dup:
                        lead_is_closed = True
                if not inelig_peer and not lead_is_closed and (row["lead_id"] is not None or cancelled_cnt > 0):
                    chat_label = (row["title"] or row["username"] or f"Диалог #{row['id']}").strip()
                    notif_kind = "urgent_reply" if cancelled_cnt > 0 else "reply"
                    notif_title = (
                        f"Срочный ответ от {chat_label} (Snooze отменён)"
                        if cancelled_cnt > 0
                        else f"Новое сообщение от {chat_label}"
                    )
                    try:
                        push_notification(
                            conn,
                            user_target="all",
                            kind=notif_kind,
                            title=notif_title,
                            body=(fields.get("preview") or "")[:240] or None,
                            dialog_id=int(row["id"]),
                            lead_id=row["lead_id"],
                            commit=False,
                        )
                    except Exception as exc:
                        logger.debug("push_notification skipped in apply_incoming: %s", exc)
    conn.commit()
    return _load_dialog_public(conn, int(row["id"]))


def apply_live_outgoing(conn, account_id: int, message: dict) -> dict | None:
    if not isinstance(message, dict) or message.get("is_group"):
        return None
    if (message.get("peer_type") or "user") != "user":
        return None
    if (message.get("direction") or "out") != "out":
        return None
    if _resolve_private_peer_id(message) is None:
        return None
    now = utc_now()
    fields = _prepare_message_fields(conn, account_id, message, now)
    ensure_dialog_notify_columns(conn)
    ensure_ai_inbox_columns(conn)

    peer_id = fields["peer_id"]
    sent_at = fields["sent_at"]
    mid = fields["mid"]
    is_edit = fields["is_edit"]

    prev_dlg = conn.execute(
        """
        SELECT * FROM dialogs
        WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
        """,
        (account_id, peer_id),
    ).fetchone()

    existing_msg = None
    ext_mid = fields.get("external_message_id")
    if prev_dlg is not None and mid is not None:
        existing_msg = conn.execute(
            """
            SELECT * FROM messages
            WHERE dialog_id = ? AND telegram_message_id = ?
            """,
            (int(prev_dlg["id"]), int(mid)),
        ).fetchone()
    if existing_msg is None and prev_dlg is not None and ext_mid:
        existing_msg = conn.execute(
            """
            SELECT * FROM messages
            WHERE dialog_id = ? AND external_message_id = ?
            """,
            (int(prev_dlg["id"]), ext_mid),
        ).fetchone()
        if existing_msg is not None and existing_msg["telegram_message_id"] is not None:
            mid = int(existing_msg["telegram_message_id"])
            fields = {**fields, "mid": mid}

    if is_edit and existing_msg is not None and not fields["has_explicit_sent_at"]:
        if existing_msg["sent_at"]:
            sent_at = str(existing_msg["sent_at"])
            fields = {**fields, "sent_at": sent_at}

    is_stale = bool(
        prev_dlg is not None
        and prev_dlg["last_message_at"]
        and _norm_ts(sent_at) < _norm_ts(prev_dlg["last_message_at"])
    )

    if prev_dlg is None:
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title, phone, provider,
                is_group, unread_count, last_message_at, last_message_preview,
                last_from_peer, muted, last_read_at, read_inbox_max_id, reply_turn_seq,
                created_at, updated_at
            ) VALUES (?, 'user', ?, ?, ?, ?, ?, 0, 0, ?, ?, 0, 0, ?, 0, 1, ?, ?)
            """,
            (
                account_id,
                peer_id,
                fields["username"],
                fields["title"],
                fields["phone"],
                fields["provider"],
                sent_at,
                fields["preview"],
                sent_at,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM dialogs WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?",
            (account_id, peer_id),
        ).fetchone()
    else:
        did = int(prev_dlg["id"])
        if is_stale or (is_edit and existing_msg is not None):
            conn.execute(
                """
                UPDATE dialogs
                SET username = COALESCE(?, username),
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    phone = COALESCE(?, phone),
                    updated_at = ?
                WHERE id = ?
                """,
                (fields["username"], fields["title"], fields["title"], fields["phone"], now, did),
            )
        else:
            prev_read = str(prev_dlg["last_read_at"]).strip() if prev_dlg["last_read_at"] else None
            eff_read_at = _pick_newer_ts(prev_read, sent_at) or now
            is_duplicate_out = existing_msg is not None and str(existing_msg["direction"]) == "out"
            turn_delta = 1 if (
                not is_duplicate_out
                or int(prev_dlg["last_from_peer"] or 0) == 1
                or int(prev_dlg["unread_count"] or 0) > 0
            ) else 0
            conn.execute(
                """
                UPDATE dialogs
                SET username = COALESCE(?, username),
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    phone = COALESCE(?, phone),
                    provider = COALESCE(?, provider),
                    unread_count = 0,
                    last_message_at = ?,
                    last_message_preview = CASE WHEN ? != '' THEN ? ELSE last_message_preview END,
                    last_from_peer = 0,
                    last_read_at = ?,
                    reply_turn_seq = COALESCE(reply_turn_seq, 0) + ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    fields["username"],
                    fields["title"],
                    fields["title"],
                    fields["phone"],
                    fields["provider"],
                    sent_at,
                    fields["preview"],
                    fields["preview"],
                    eff_read_at,
                    turn_delta,
                    now,
                    did,
                ),
            )
        row = conn.execute("SELECT * FROM dialogs WHERE id = ?", (did,)).fetchone()

    try:
        _upsert_dialog_message_row(conn, int(row["id"]), "out", fields, now)
    except sqlite3.IntegrityError:
        pass
    conn.commit()
    return _load_dialog_public(conn, int(row["id"]))


def apply_inbox_read_update(
    conn,
    account_id: int,
    peer_id: int,
    max_id: int | None = None,
) -> dict | None:
    ensure_dialog_notify_columns(conn)
    row = conn.execute(
        """
        SELECT * FROM dialogs
        WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
        """,
        (int(account_id), int(peer_id)),
    ).fetchone()
    if row is None:
        return None
    updated = _advance_dialog_read_state(
        conn,
        row,
        utc_now(),
        max_id=int(max_id) if max_id is not None else None,
        force_bump_turn=False,
    )
    conn.commit()
    return _load_dialog_public(conn, int(updated["id"]))


def _is_vacancy_campaign_meta(
    name: str | None, leadgen_sources_json: str | None = None
) -> bool:
    return is_vacancy_campaign_meta(name, leadgen_sources_json)


def _person_is_crm_relevant(
    conn,
    account_id: int,
    peer_id: int,
    username: str | None,
    phone: str | None,
    *,
    is_bot: bool = False,
) -> bool:
    clean_u = clean_tg_username_lookup(username)
    clean_p = (phone or "").strip()
    p_digits = re.sub(r"\D", "", clean_p)

    inelig, _ = is_ineligible_reply_notify_peer(
        conn,
        peer_id=int(peer_id) if peer_id is not None else None,
        username=clean_u or None,
        phone=clean_p or None,
        account_id=int(account_id) if account_id is not None else None,
        is_bot=bool(is_bot),
    )
    if inelig:
        return False

    dlg_existing = conn.execute(
        """
        SELECT lead_id FROM dialogs
        WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
        LIMIT 1
        """,
        (int(account_id), int(peer_id)),
    ).fetchone()
    lead_clauses = ["telegram_user_id = ?"]
    lead_params: list = [int(peer_id)]
    if clean_u:
        lead_clauses.append(f"(username IS NOT NULL AND {_sql_norm_uname_expr('username')} = ?)")
        lead_params.append(clean_u)
    if clean_p:
        lead_clauses.append("phone = ?")
        lead_params.append(clean_p)
    if len(p_digits) >= 7:
        lead_clauses.append("phone = ?")
        lead_params.append(p_digits)
        lead_clauses.append("phone = ?")
        lead_params.append(f"+{p_digits}")

    matched_leads = conn.execute(
        f"SELECT id, status FROM leads WHERE {' OR '.join(lead_clauses)}",
        lead_params,
    ).fetchall()
    has_won_lead = False
    for lr in matched_leads:
        raw_st = str(lr["status"] or "").strip().lower()
        try:
            norm_st = normalize_status(raw_st, conn).strip().lower() if raw_st else ""
        except ValueError:
            norm_st = raw_st
        if raw_st in ("won", "signed") or norm_st == "won":
            has_won_lead = True
            break

    rec_clauses = ["cr.telegram_user_id = ?"]
    rec_params: list = [int(peer_id)]
    if clean_u:
        rec_clauses.append(f"(cr.username IS NOT NULL AND {_sql_norm_uname_expr('cr.username')} = ?)")
        rec_params.append(clean_u)
    if clean_p:
        rec_clauses.append("cr.phone = ?")
        rec_params.append(clean_p)
    if len(p_digits) >= 7:
        rec_clauses.append("cr.phone = ?")
        rec_params.append(p_digits)
        rec_clauses.append("cr.phone = ?")
        rec_params.append(f"+{p_digits}")

    has_vac_rec = False
    has_reg_active_rec = False
    has_reg_any_rec = False
    for rrow in conn.execute(
        f"""
        SELECT cr.status, cr.current_step, cr.last_sent_at, cr.error_text,
               c.name AS camp_name, c.leadgen_sources_json AS camp_sources
        FROM campaign_recipients cr
        LEFT JOIN campaigns c ON c.id = cr.campaign_id
        WHERE {' OR '.join(rec_clauses)}
        """,
        rec_params,
    ).fetchall():
        is_vac = _is_vacancy_campaign_meta(rrow["camp_name"], rrow["camp_sources"])
        if is_vac:
            has_vac_rec = True
        else:
            has_reg_any_rec = True
            if is_recipient_contacted_outreach(
                rrow["status"], rrow["current_step"], rrow["last_sent_at"], rrow["error_text"]
            ):
                has_reg_active_rec = True

    if has_vac_rec and not has_reg_any_rec and not has_won_lead:
        return False

    if dlg_existing is not None and dlg_existing["lead_id"] is not None:
        return True
    if matched_leads:
        return True
    if has_reg_active_rec:
        return True

    return False


def sync_inbox(
    conn,
    account_id: int,
    people: list,
    opener=None,
    crm_only: bool = False,
    notify: bool = True,
) -> list:
    ensure_dialog_notify_columns(conn)
    acc_provider = _account_provider(conn, account_id, require_exists=True)
    now = utc_now()
    saved = []
    try:
        for person in people or []:
            if not isinstance(person, dict) or person.get("is_group"):
                continue
            if (person.get("peer_type") or "user") != "user":
                continue
            peer_id = _resolve_private_peer_id(person)
            if peer_id is None:
                continue
            if crm_only:
                username = clean_tg_username_lookup(person.get("username")) or None
                provider = str(person.get("provider") or acc_provider or "telegram").strip().lower()
                phone = _extract_dialog_phone(person, int(peer_id), provider)
                if not _person_is_crm_relevant(
                    conn,
                    account_id,
                    int(peer_id),
                    username,
                    phone,
                    is_bot=bool(person.get("is_bot")),
                ):
                    continue
            item = _upsert_snapshot_dialog(
                conn,
                account_id,
                person,
                acc_provider,
                now,
                opener=opener,
                source="sync_inbox",
                notify=bool(notify),
            )
            if item is not None:
                saved.append(item)
        repair_dialog_last_from_peer_drift(conn, account_id=account_id, commit=False)
        conn.commit()
    except (sqlite3.IntegrityError, TypeError, ValueError) as exc:
        conn.rollback()
        raise ValueError("Не удалось записать входящие") from exc
    return saved


def repair_dialog_last_from_peer_drift(
    conn,
    *,
    account_id: int | None = None,
    commit: bool = True,
) -> dict[str, int]:
    """Reconcile dialogs.last_from_peer against the actual latest row in messages.

    Preserves dialogs whose snapshot is genuinely newer than the latest cached
    message (is_newer_dialog_snapshot_unbacked == True).
    """
    params: list = []
    where = ""
    if account_id is not None and int(account_id) != 0:
        where = "WHERE d.account_id = ?"
        params.append(int(account_id))

    dlg_rows = conn.execute(
        f"""
        SELECT d.id, d.last_from_peer, d.last_message_at, d.last_message_preview
        FROM dialogs d
        {where}
        """,
        params,
    ).fetchall()
    if not dlg_rows:
        return {"checked": 0, "repaired": 0, "repaired_to_in": 0, "repaired_to_out": 0}

    dlg_map = {int(r["id"]): r for r in dlg_rows}
    latest_by_dlg: dict[int, tuple[tuple[str, int], str, str, str]] = {}
    dids = list(dlg_map.keys())
    for start in range(0, len(dids), 400):
        chunk = dids[start : start + 400]
        ph = ",".join("?" for _ in chunk)
        for m in conn.execute(
            f"""
            SELECT id, dialog_id, direction, text, sent_at
            FROM messages
            WHERE dialog_id IN ({ph})
            """,
            chunk,
        ).fetchall():
            did = int(m["dialog_id"])
            direction = str(m["direction"] or "").strip().lower()
            if direction not in ("in", "out"):
                continue
            ts = _norm_ts(m["sent_at"])
            key = (ts, int(m["id"]))
            prev = latest_by_dlg.get(did)
            if prev is None or key > prev[0]:
                latest_by_dlg[did] = (
                    key,
                    direction,
                    str(m["sent_at"] or ""),
                    str(m["text"] or ""),
                )

    now = utc_now()
    checked = 0
    repaired = 0
    repaired_in = 0
    repaired_out = 0
    for did, (_key, m_dir, m_sent_at, m_text) in latest_by_dlg.items():
        drow = dlg_map[did]
        checked += 1
        cur_lfp = int(drow["last_from_peer"] or 0)
        expected_lfp = 1 if m_dir == "in" else 0
        if cur_lfp == expected_lfp:
            continue
        if is_newer_dialog_snapshot_unbacked(
            drow["last_message_preview"],
            drow["last_message_at"],
            cur_lfp,
            m_text,
            m_sent_at,
            m_dir,
        ):
            continue
        conn.execute(
            "UPDATE dialogs SET last_from_peer = ?, updated_at = ? WHERE id = ?",
            (expected_lfp, now, did),
        )
        repaired += 1
        if expected_lfp == 1:
            repaired_in += 1
        else:
            repaired_out += 1

    if repaired and commit:
        conn.commit()
    return {
        "checked": checked,
        "repaired": repaired,
        "repaired_to_in": repaired_in,
        "repaired_to_out": repaired_out,
    }


class InboxResultList(list):
    def __init__(
        self,
        items=(),
        counts: dict | None = None,
        workspace_total_dialogs: int | None = None,
    ):
        super().__init__(items)
        self.counts = counts or {
            "waiting": 0,
            "our_turn": 0,
            "unread": 0,
            "groups": 0,
            "muted": 0,
        }
        self.workspace_total_dialogs = (
            int(workspace_total_dialogs)
            if workspace_total_dialogs is not None
            else len(self)
        )


_INBOX_SELECT_SQL = """
    SELECT
        d.*,
        COALESCE(d.provider, a.provider, 'telegram') AS provider,
        d.phone AS phone,
        a.phone AS account_phone,
        COALESCE(a.telegram_name, a.telegram_username, a.phone) AS account_name,
        a.telegram_username AS account_username,
        COALESCE(
            d.lead_id,
            (SELECT l.id FROM leads l WHERE l.telegram_user_id = d.peer_id AND (l.account_id = d.account_id OR l.account_id IS NULL) ORDER BY l.account_id DESC, l.id LIMIT 1),
            (SELECT l.id FROM leads l WHERE l.telegram_user_id = d.peer_id ORDER BY l.id LIMIT 1)
        ) AS resolved_lead_id,
        COALESCE(
            (SELECT l.status FROM leads l WHERE l.id = d.lead_id LIMIT 1),
            (SELECT l.status FROM leads l WHERE l.telegram_user_id = d.peer_id AND (l.account_id = d.account_id OR l.account_id IS NULL) ORDER BY l.account_id DESC, l.id LIMIT 1),
            (SELECT l.status FROM leads l WHERE l.telegram_user_id = d.peer_id ORDER BY l.id LIMIT 1)
        ) AS lead_status,
        COALESCE(
            (SELECT l.airtable_status FROM leads l WHERE l.id = d.lead_id LIMIT 1),
            (SELECT l.airtable_status FROM leads l WHERE l.telegram_user_id = d.peer_id AND (l.account_id = d.account_id OR l.account_id IS NULL) ORDER BY l.account_id DESC, l.id LIMIT 1),
            (SELECT l.airtable_status FROM leads l WHERE l.telegram_user_id = d.peer_id ORDER BY l.id LIMIT 1)
        ) AS lead_airtable_status
    FROM dialogs d
    JOIN accounts a ON a.id = d.account_id
"""


_NON_DIGIT_RE = re.compile(r"\D")
_INBOX_ROWS_CACHE_LOCK = threading.Lock()
_INBOX_ROWS_CACHE: dict[tuple, tuple[float, list[dict]]] = {}
_INBOX_ROWS_CACHE_TTL = 3.0

_AVATAR_SCAN_LOCK = threading.Lock()
_AVATAR_SCAN_CACHE: dict[str, tuple[float, int, frozenset[int], frozenset[int]]] = {}
_AVATAR_SCAN_TTL_SECONDS = 15.0


def _invalidate_avatar_cache_sets() -> None:
    key = str(INBOX_MEDIA_DIR)
    with _AVATAR_SCAN_LOCK:
        _AVATAR_SCAN_CACHE.pop(key, None)


def _inbox_cache_sig(conn) -> tuple[str, tuple[int, int, int, int]] | None:
    if getattr(conn, "in_transaction", False):
        return None
    db_p = getattr(conn, "_db_file_path", None)
    if not db_p:
        return None
    try:
        st_db = os.stat(db_p)
        try:
            st_wal = os.stat(f"{db_p}-wal")
            wal_sig = (st_wal.st_mtime_ns, st_wal.st_size)
        except OSError:
            wal_sig = (0, 0)
        return (str(db_p), (st_db.st_mtime_ns, st_db.st_size, wal_sig[0], wal_sig[1]))
    except OSError:
        return None


def _resolve_missing_lead_status_by_phone(conn, dialogs: list[dict]) -> None:
    need_resolve = [
        d for d in dialogs
        if (not d.get("lead_status") or not d.get("lead_id"))
        and (d.get("username") or d.get("phone"))
    ]
    if not need_resolve:
        return
    lead_rows = conn.execute(
        "SELECT id, account_id, username, phone, status FROM leads ORDER BY id ASC"
    ).fetchall()
    if not lead_rows:
        return
    by_uname: dict[str, list[dict]] = {}
    by_digits: dict[str, list[dict]] = {}
    for lr in lead_rows:
        ld = as_dict(lr)
        uname = clean_tg_username_lookup(ld.get("username"))
        if uname:
            by_uname.setdefault(uname, []).append(ld)
        digits = _NON_DIGIT_RE.sub("", str(ld.get("phone") or ""))
        if len(digits) >= 7:
            by_digits.setdefault(digits, []).append(ld)
            if len(digits) > 10:
                by_digits.setdefault(digits[-10:], []).append(ld)
    for d in need_resolve:
        acc_id = d.get("account_id")
        candidates = None
        uname = clean_tg_username_lookup(d.get("username"))
        if uname and uname in by_uname:
            candidates = by_uname[uname]
        if not candidates and d.get("phone"):
            digits = _NON_DIGIT_RE.sub("", str(d.get("phone") or ""))
            if len(digits) >= 7:
                candidates = by_digits.get(digits) or (by_digits.get(digits[-10:]) if len(digits) > 10 else None)
        if not candidates:
            continue
        best = sorted(
            candidates,
            key=lambda c: (
                0 if c.get("account_id") == acc_id else (1 if c.get("account_id") is None else 2),
                int(c.get("id") or 0),
            ),
        )[0]
        if not d.get("lead_status") and best.get("status"):
            d["lead_status"] = best["status"]
        if not d.get("lead_airtable_status") and best.get("airtable_status"):
            d["lead_airtable_status"] = best["airtable_status"]
        if not d.get("lead_id") and best.get("id"):
            d["lead_id"] = best["id"]
        d["is_waiting_our_answer"] = is_waiting_our_answer(
            d.get("last_from_peer"), d.get("lead_status"), d.get("lead_airtable_status")
        )


def _filter_crm_only_rows(conn, rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    rec_rows = conn.execute(
        """
        SELECT cr.lead_id, cr.telegram_user_id, cr.username, cr.phone,
               cr.status, cr.current_step, cr.last_sent_at, cr.sent_account_id,
               cr.assigned_account_id, cr.error_text,
               c.name AS camp_name, c.leadgen_sources_json AS camp_sources
        FROM campaign_recipients cr
        LEFT JOIN campaigns c ON c.id = cr.campaign_id
        """
    ).fetchall()
    recs_by_lid: dict[int, list[dict]] = {}
    recs_by_tgid: dict[int, list[dict]] = {}
    recs_by_uname: dict[str, list[dict]] = {}
    recs_by_phone: dict[str, list[dict]] = {}
    for rr in rec_rows:
        rec_meta = {
            "status": str(rr["status"] or "").strip().lower(),
            "current_step": int(rr["current_step"] or 0),
            "last_sent_at": str(rr["last_sent_at"] or "").strip(),
            "sent_account_id": int(rr["sent_account_id"]) if rr["sent_account_id"] is not None else None,
            "assigned_account_id": int(rr["assigned_account_id"]) if rr["assigned_account_id"] is not None else None,
            "error_text": str(rr["error_text"] or "").strip(),
            "is_vacancy": _is_vacancy_campaign_meta(rr["camp_name"], rr["camp_sources"]),
        }
        if rr["lead_id"] is not None:
            recs_by_lid.setdefault(int(rr["lead_id"]), []).append(rec_meta)
        if rr["telegram_user_id"] is not None:
            recs_by_tgid.setdefault(int(rr["telegram_user_id"]), []).append(rec_meta)
        if rr["username"]:
            u = clean_tg_username_lookup(rr["username"])
            if u:
                recs_by_uname.setdefault(u, []).append(rec_meta)
        if rr["phone"]:
            p_dig = _NON_DIGIT_RE.sub("", str(rr["phone"]))
            if len(p_dig) >= 7:
                recs_by_phone.setdefault(p_dig, []).append(rec_meta)

    in_msg_dialog_ids: set[int] = set()
    any_msg_dialog_ids: set[int] = set()
    dialog_ids = [int(r["id"]) for r in rows if r.get("id") is not None]
    for start in range(0, len(dialog_ids), 400):
        chunk_dids = dialog_ids[start : start + 400]
        ph_dids = ",".join("?" for _ in chunk_dids)
        for mrow in conn.execute(
            f"""
            SELECT dialog_id, MAX(CASE WHEN direction = 'in' THEN 1 ELSE 0 END) AS has_in
            FROM messages
            WHERE dialog_id IN ({ph_dids})
            GROUP BY dialog_id
            """,
            chunk_dids,
        ).fetchall():
            did_m = int(mrow["dialog_id"])
            any_msg_dialog_ids.add(did_m)
            if int(mrow["has_in"] or 0) == 1:
                in_msg_dialog_ids.add(did_m)

    active_deal_statuses = {
        "talking",
        "call_scheduled",
        "won",
        "in conversation",
        "call scheduled",
        "signed",
    }
    inelig_ctx = build_ineligible_peer_context(conn)
    norm_status_cache: dict[str, str] = {}
    filtered = []
    for row in rows:
        if int(row.get("is_group") or 0) != 0:
            continue
        if (row.get("peer_type") or "user") != "user":
            continue

        row_acc_id = int(row["account_id"]) if row.get("account_id") is not None else None
        tg_id = row.get("telegram_user_id")
        uname = clean_tg_username_lookup(row.get("username"))
        p_dig = _NON_DIGIT_RE.sub("", str(row.get("phone") or ""))

        inelig, _ = is_ineligible_reply_notify_peer(
            conn,
            peer_id=int(tg_id) if tg_id is not None else None,
            username=uname or None,
            phone=row.get("phone"),
            account_id=row_acc_id,
            is_bot=bool(row.get("is_bot")),
            preloaded_ctx=inelig_ctx,
        )
        if inelig:
            continue

        dlg_id = int(row["id"]) if row.get("id") is not None else None
        if not str(row.get("last_message_preview") or "").strip() and (
            dlg_id is None or dlg_id not in any_msg_dialog_ids
        ):
            continue

        matched_recs: list[dict] = []
        lid = row.get("lead_id")
        if lid is not None and int(lid) in recs_by_lid:
            matched_recs.extend(recs_by_lid[int(lid)])
        if tg_id is not None and int(tg_id) in recs_by_tgid:
            matched_recs.extend(recs_by_tgid[int(tg_id)])
        if uname and uname in recs_by_uname:
            matched_recs.extend(recs_by_uname[uname])
        if len(p_dig) >= 7 and p_dig in recs_by_phone:
            matched_recs.extend(recs_by_phone[p_dig])

        reg_recs = [rc for rc in matched_recs if not rc["is_vacancy"]]
        vac_recs = [rc for rc in matched_recs if rc["is_vacancy"]]

        raw_lstatus = str(row.get("lead_status") or "").strip().lower()
        if not raw_lstatus:
            norm_lstatus = ""
        elif raw_lstatus in norm_status_cache:
            norm_lstatus = norm_status_cache[raw_lstatus]
        else:
            try:
                norm_lstatus = normalize_status(raw_lstatus, conn).strip().lower()
            except ValueError:
                norm_lstatus = raw_lstatus
            norm_status_cache[raw_lstatus] = norm_lstatus

        if vac_recs and not reg_recs and norm_lstatus != "won":
            continue

        has_any_rec = len(reg_recs) > 0
        peer_has_replied_signal = (
            int(row.get("last_from_peer") or 0) == 1
            or (dlg_id is not None and dlg_id in in_msg_dialog_ids)
        )
        has_valid_replied_rec = False
        for rc in reg_recs:
            if rc["current_step"] < 1 or not rc["last_sent_at"]:
                continue
            if not is_recipient_contacted_outreach(
                rc["status"], rc["current_step"], rc["last_sent_at"], rc["error_text"]
            ):
                continue
            eff_sent_acc = (
                rc["sent_account_id"]
                if rc["sent_account_id"] is not None
                else rc["assigned_account_id"]
            )
            if not (eff_sent_acc is None or row_acc_id is None or eff_sent_acc == row_acc_id):
                continue
            if rc["status"] == "replied" or peer_has_replied_signal:
                has_valid_replied_rec = True
                break
        has_lead = bool(row.get("lead_id") is not None or row.get("lead_status"))

        if not has_lead and not has_valid_replied_rec:
            continue

        if has_any_rec and not has_valid_replied_rec:
            last_from_peer = int(row.get("last_from_peer") or 0)
            has_in_msg = dlg_id is not None and dlg_id in in_msg_dialog_ids
            is_active_deal = (
                raw_lstatus in active_deal_statuses
                or norm_lstatus in ("talking", "call_scheduled", "won")
            )
            if last_from_peer == 0 and not has_in_msg and not is_active_deal:
                continue

        filtered.append(row)
    return filtered


def _attach_last_message_is_read(conn, dialogs: list[dict]) -> None:
    """Populate last_message_is_read cleanly in one batched SQL query per 400 dialogs."""
    if not dialogs:
        return
    out_dlg_ids = sorted(
        {
            int(d["id"])
            for d in dialogs
            if d.get("id") is not None
            and int(d.get("last_from_peer") or 0) == 0
            and int(d.get("read_outbox_max_id") or 0) > 0
        }
    )
    max_out_by_dlg: dict[int, int] = {}
    for start in range(0, len(out_dlg_ids), 400):
        chunk = out_dlg_ids[start : start + 400]
        ph = ",".join("?" for _ in chunk)
        try:
            for row in conn.execute(
                f"""
                SELECT dialog_id, MAX(COALESCE(telegram_message_id, 0)) AS max_out_tg_id
                FROM messages
                WHERE direction = 'out' AND dialog_id IN ({ph})
                GROUP BY dialog_id
                """,
                chunk,
            ).fetchall():
                max_out_by_dlg[int(row["dialog_id"])] = int(row["max_out_tg_id"] or 0)
        except sqlite3.OperationalError:
            pass
    for d in dialogs:
        outbox_max = int(d.get("read_outbox_max_id") or 0)
        if int(d.get("last_from_peer") or 0) == 0 and outbox_max > 0:
            max_out_tg = max_out_by_dlg.get(int(d["id"]), 0)
            d["last_message_is_read"] = bool(max_out_tg > 0 and max_out_tg <= outbox_max)
        else:
            d["last_message_is_read"] = False


_SLA_LEVEL_RANK = {"none": 0, "warn_5m": 1, "breach_15m": 2}


def _is_hot_sla_row(row: dict) -> bool:
    if row.get("sla_level") in ("warn_5m", "breach_15m"):
        return True
    return bool(
        row.get("ai_intent") in HOT_INTENTS
        and int(row.get("last_from_peer") or 0) == 1
        and int(row.get("is_group") or 0) == 0
        and int(row.get("is_bot") or 0) == 0
        and not is_closed_lead_status(
            row.get("lead_status"), row.get("lead_airtable_status")
        )
    )


def _attach_ai_inbox_signals(conn, dialogs: list[dict], *, now_utc=None) -> None:
    """Attach ai_intent, sla_level, sla_wait_minutes & is_ghosting_rescue in batched queries."""
    if not dialogs:
        return
    ensure_ai_inbox_columns(conn)

    # Batched airtable_status lookup when not yet attached on flat rows
    at_status_by_lid: dict[int, str] = {}
    need_at_lids = sorted(
        {
            int(d["lead_id"])
            for d in dialogs
            if d.get("lead_id") is not None and "lead_airtable_status" not in d
        }
    )
    for start in range(0, len(need_at_lids), 400):
        chunk = need_at_lids[start : start + 400]
        ph = ",".join("?" for _ in chunk)
        try:
            for lr in conn.execute(
                f"SELECT id, airtable_status FROM leads WHERE id IN ({ph})",
                chunk,
            ).fetchall():
                if lr["airtable_status"]:
                    at_status_by_lid[int(lr["id"])] = str(lr["airtable_status"])
        except sqlite3.OperationalError as exc:
            logger.debug("airtable_status batch lookup skipped: %s", exc)

    # Identify ghosting candidates needing inbound message hot-intent verification
    ghost_check_ids: list[int] = []
    for d in dialogs:
        if (
            d.get("id") is not None
            and int(d.get("last_from_peer") or 0) == 0
            and int(d.get("is_group") or 0) == 0
            and int(d.get("is_bot") or 0) == 0
            and str(d.get("ai_intent") or "").strip().lower() != "not_interested"
            and d.get("ai_intent") not in HOT_INTENTS
            and d.get("last_message_at")
        ):
            lid = d.get("lead_id")
            at_st = d.get("lead_airtable_status") or (
                at_status_by_lid.get(int(lid)) if lid is not None else None
            )
            if is_dialog_ghosting_rescue(
                ai_intent=None,
                had_hot_inbound=True,
                last_from_peer=0,
                last_message_at=d.get("last_message_at"),
                lead_status=d.get("lead_status"),
                lead_airtable_status=at_st,
                is_group=d.get("is_group"),
                is_bot=d.get("is_bot"),
                now_utc=now_utc,
            ):
                ghost_check_ids.append(int(d["id"]))

    hot_in_dlg_ids: set[int] = set()
    if ghost_check_ids:
        try:
            msg_cols = get_table_columns(conn, "messages")
            has_tr = "transcript_text" in msg_cols
            tr_sel = ", transcript_text" if has_tr else ", NULL AS transcript_text"
            for start in range(0, len(ghost_check_ids), 400):
                chunk = ghost_check_ids[start : start + 400]
                ph = ",".join("?" for _ in chunk)
                for mrow in conn.execute(
                    f"""
                    SELECT dialog_id, text {tr_sel}
                    FROM messages
                    WHERE direction = 'in' AND dialog_id IN ({ph})
                    ORDER BY id DESC
                    """,
                    chunk,
                ).fetchall():
                    did_m = int(mrow["dialog_id"])
                    if did_m in hot_in_dlg_ids:
                        continue
                    combined = " ".join(
                        p for p in (str(mrow["text"] or ""), str(mrow["transcript_text"] or "")) if p.strip()
                    )
                    if combined and classify_incoming_intent(combined).get("is_hot"):
                        hot_in_dlg_ids.add(did_m)
        except sqlite3.OperationalError as exc:
            logger.debug("ghosting inbound check skipped: %s", exc)

    for d in dialogs:
        lid = d.get("lead_id")
        at_st = d.get("lead_airtable_status") or (
            at_status_by_lid.get(int(lid)) if lid is not None else None
        )
        ai_intent = str(d.get("ai_intent") or "").strip().lower() or None
        d["ai_intent"] = ai_intent

        sla_level, sla_wait_min = compute_dialog_sla(
            ai_intent=ai_intent,
            last_from_peer=d.get("last_from_peer"),
            last_message_at=d.get("last_message_at"),
            lead_status=d.get("lead_status"),
            lead_airtable_status=at_st,
            is_group=d.get("is_group"),
            is_bot=d.get("is_bot"),
            now_utc=now_utc,
        )
        d["sla_level"] = sla_level
        d["sla_wait_minutes"] = sla_wait_min

        did_val = int(d["id"]) if d.get("id") is not None else None
        d["is_ghosting_rescue"] = is_dialog_ghosting_rescue(
            ai_intent=ai_intent,
            had_hot_inbound=bool(did_val is not None and did_val in hot_in_dlg_ids),
            last_from_peer=d.get("last_from_peer"),
            last_message_at=d.get("last_message_at"),
            lead_status=d.get("lead_status"),
            lead_airtable_status=at_st,
            is_group=d.get("is_group"),
            is_bot=d.get("is_bot"),
            now_utc=now_utc,
        )


def _query_inbox_rows(
    conn,
    account_id: int | None = None,
    q: str = "",
    provider: str | None = None,
    status: str | None = None,
    crm_only: bool = False,
) -> list[dict]:
    where_clauses = [
        "(d.peer_type = 'user' OR d.is_group = 1)",
        "COALESCE(d.peer_id, 0) != 178220800",
        "lower(COALESCE(d.username, '')) != 'spambot'",
    ]
    if crm_only:
        where_clauses.append("d.peer_type = 'user'")
        where_clauses.append("COALESCE(d.is_group, 0) = 0")
    params: list = []

    if account_id is not None and int(account_id) != 0:
        acc_id = int(account_id)
        account = conn.execute("SELECT id FROM accounts WHERE id = ?", (acc_id,)).fetchone()
        if account is None:
            raise LookupError("account")
        where_clauses.append("d.account_id = ?")
        params.append(acc_id)

    clean_provider = (provider or "").strip().lower()
    if clean_provider in ("telegram", "whatsapp"):
        where_clauses.append("lower(COALESCE(d.provider, a.provider, 'telegram')) = ?")
        params.append(clean_provider)

    acc_key = int(account_id) if (account_id is not None and int(account_id) != 0) else 0
    cache_sig = _inbox_cache_sig(conn)
    cache_key = (
        cache_sig[0],
        cache_sig[1],
        acc_key,
        clean_provider,
        bool(crm_only),
        str(INBOX_MEDIA_DIR),
    ) if cache_sig is not None else None
    found: list[dict] | None = None
    if cache_key is not None:
        now_m = time.monotonic()
        with _INBOX_ROWS_CACHE_LOCK:
            hit = _INBOX_ROWS_CACHE.get(cache_key)
            if hit is not None and (now_m - hit[0]) < _INBOX_ROWS_CACHE_TTL:
                found = [dict(item) for item in hit[1]]

    if found is None:
        sql = (
            f"{_INBOX_SELECT_SQL} "
            f"WHERE {' AND '.join(where_clauses)} "
            "ORDER BY (d.last_message_at IS NULL), d.last_message_at DESC, d.updated_at DESC, d.id DESC"
        )
        rows = conn.execute(sql, params).fetchall()
        found = [_public(row) for row in rows]
        _resolve_missing_lead_status_by_phone(conn, found)

        if crm_only:
            found = _filter_crm_only_rows(conn, found)
        _attach_last_message_is_read(conn, found)
        _attach_ai_inbox_signals(conn, found)
        _attach_avatar_cache_flags(found)
        if cache_key is not None:
            now_m = time.monotonic()
            snapshot_rows = [dict(item) for item in found]
            with _INBOX_ROWS_CACHE_LOCK:
                if len(_INBOX_ROWS_CACHE) > 32:
                    _INBOX_ROWS_CACHE.clear()
                _INBOX_ROWS_CACHE[cache_key] = (now_m, snapshot_rows)

    raw_status = (status or "").strip()
    if raw_status:
        try:
            clean_status = normalize_status(raw_status, conn).strip().lower()
        except ValueError:
            clean_status = raw_status.lower()
        norm_cache_s: dict[str, str] = {}
        matched_s: list[dict] = []
        for row in found:
            lst = row.get("lead_status")
            if not lst:
                continue
            lst_low = str(lst).strip().lower()
            if lst_low == clean_status:
                matched_s.append(row)
                continue
            norm_val = norm_cache_s.get(lst_low)
            if norm_val is None:
                norm_val = normalize_status(str(lst), conn).strip().lower()
                norm_cache_s[lst_low] = norm_val
            if norm_val == clean_status:
                matched_s.append(row)
        found = matched_s

    needle = (q or "").strip()
    if needle.startswith("@"):
        needle = needle[1:]
    if needle:
        folded = needle.casefold()
        needle_digits = _NON_DIGIT_RE.sub("", needle)
        lead_search_by_id: dict[int, tuple[str, str, str]] = {}
        try:
            for lr in conn.execute(
                "SELECT id, name, company, note FROM leads"
            ).fetchall():
                lead_search_by_id[int(lr["id"])] = (
                    str(lr["name"] or ""),
                    str(lr["company"] or ""),
                    str(lr["note"] or ""),
                )
        except Exception:
            pass
        matched = []
        for row in found:
            phone_str = row.get("phone") or ""
            phone_digits = _NON_DIGIT_RE.sub("", phone_str)
            lid = row.get("lead_id")
            l_name, l_company, l_note = (
                lead_search_by_id.get(int(lid), ("", "", ""))
                if lid is not None
                else ("", "", "")
            )
            clean_acc_u = clean_tg_username(row.get("account_username"))
            blob = " ".join((
                row.get("name") or "",
                row.get("username") or "",
                phone_str,
                phone_digits,
                str(row.get("telegram_user_id") or ""),
                row.get("last_message_preview") or "",
                l_name,
                l_company,
                l_note,
                row.get("account_name") or "",
                clean_acc_u,
                f"@{clean_acc_u}" if clean_acc_u else "",
                row.get("account_phone") or "",
                row.get("provider") or "",
            )).casefold()
            if folded in blob or (needle_digits and len(needle_digits) >= 3 and needle_digits in phone_digits):
                matched.append(row)
        found = matched

    return found


def compute_inbox_counts(dialogs: list[dict], *, include_ai_counts: bool = False) -> dict:
    out = {
        "waiting": sum(
            1
            for d in dialogs
            if is_waiting_our_answer(
                d.get("last_from_peer"), d.get("lead_status"), d.get("lead_airtable_status")
            )
        ),
        "our_turn": sum(1 for d in dialogs if int(d.get("last_from_peer") or 0) == 0),
        "unread": sum(1 for d in dialogs if int(d.get("unread_count") or 0) > 0),
        "groups": sum(1 for d in dialogs if int(d.get("is_group") or 0) == 1),
        "muted": sum(1 for d in dialogs if int(d.get("muted") or 0) == 1),
    }
    hot_sla = sum(1 for d in dialogs if _is_hot_sla_row(d))
    ghosting_rescue = sum(1 for d in dialogs if bool(d.get("is_ghosting_rescue")))
    if include_ai_counts or hot_sla > 0:
        out["hot_sla"] = hot_sla
    if include_ai_counts or ghosting_rescue > 0:
        out["ghosting_rescue"] = ghosting_rescue
    return out


def get_workspace_total_dialogs(conn, *, crm_only: bool = True) -> int:
    return len(_query_inbox_rows(conn, account_id=None, crm_only=crm_only))


def get_inbox_counts(
    conn,
    account_id: int | None = None,
    q: str = "",
    provider: str | None = None,
    status: str | None = None,
    crm_only: bool = False,
    *,
    include_ai_counts: bool = False,
) -> dict:
    base_rows = _query_inbox_rows(
        conn,
        account_id=account_id,
        q=q,
        provider=provider,
        status=status,
        crm_only=crm_only,
    )
    return compute_inbox_counts(base_rows, include_ai_counts=include_ai_counts)


def _matches_chips(row: dict, chips: set[str]) -> bool:
    if "waiting" in chips and not is_waiting_our_answer(
        row.get("last_from_peer"), row.get("lead_status"), row.get("lead_airtable_status")
    ):
        return False
    if "our_turn" in chips and int(row.get("last_from_peer") or 0) != 0:
        return False
    if "unread" in chips and int(row.get("unread_count") or 0) <= 0:
        return False
    if "groups" in chips and int(row.get("is_group") or 0) != 1:
        return False
    if "muted" in chips and int(row.get("muted") or 0) != 1:
        return False
    if "hot_sla" in chips and not _is_hot_sla_row(row):
        return False
    if "ghosting_rescue" in chips and not bool(row.get("is_ghosting_rescue")):
        return False
    return True


def list_inbox(
    conn,
    account_id: int | None = None,
    q: str = "",
    chip: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    with_counts: bool = False,
    crm_only: bool = False,
    limit: int | None = None,
) -> list | dict:
    base_rows = _query_inbox_rows(
        conn,
        account_id=account_id,
        q=q,
        provider=provider,
        status=status,
        crm_only=crm_only,
    )
    counts = compute_inbox_counts(base_rows)
    is_unfiltered_workspace = (
        (account_id is None or int(account_id) == 0)
        and not (q or "").strip()
        and not (provider or "").strip()
        and not (status or "").strip()
    )
    workspace_total = (
        len(base_rows)
        if is_unfiltered_workspace
        else len(_query_inbox_rows(conn, account_id=None, crm_only=crm_only))
    )

    chips = {c.strip().lower() for c in (chip or "").split(",") if c.strip()}
    if chips:
        filtered = [row for row in base_rows if _matches_chips(row, chips)]
    else:
        filtered = base_rows

    if limit is not None:
        lim = int(limit)
        capped = filtered if lim <= 0 else filtered[:lim]
    else:
        has_explicit_filter = bool(
            chips
            or (q or "").strip()
            or (provider or "").strip()
            or (status or "").strip()
            or crm_only
        )
        if has_explicit_filter:
            cap = 2000
        else:
            cap = 60 if (account_id is None or int(account_id) == 0) else 30
        capped = filtered[:cap]

    if with_counts:
        return {
            "dialogs": capped,
            "items": capped,
            "counts": counts,
            "workspace_total_dialogs": workspace_total,
            "total_dialogs": workspace_total,
        }
    return InboxResultList(capped, counts=counts, workspace_total_dialogs=workspace_total)


def _unified_group_key(row: dict) -> tuple:
    prov = str(row.get("provider") or "telegram").strip().lower() or "telegram"
    lid = row.get("lead_id")
    if lid is not None:
        return (prov, "lead", int(lid))
    peer_int = safe_int(row.get("telegram_user_id"))
    if peer_int is not None and peer_int != 0:
        return (prov, "peer", peer_int)
    uname = clean_tg_username_lookup(row.get("username"))
    if uname:
        return (prov, "uname", uname)
    return (prov, "dlg", int(row["id"]))


def _unified_row_sort_key(row: dict, *, waiting: bool | None = None) -> tuple:
    ts_norm = _norm_ts(row.get("last_message_at"))
    wait_flag = (
        bool(row.get("is_waiting_our_answer")) if waiting is None else bool(waiting)
    )
    hot_pin = 1 if (row.get("ai_intent") in HOT_INTENTS and wait_flag) else 0
    return (
        hot_pin,
        1 if ts_norm else 0,
        ts_norm,
        1 if wait_flag else 0,
        int(row.get("id") or row.get("primary_dialog_id") or 0),
    )


def _compute_grouped_inbox_counts(groups: list[dict], *, include_ai_counts: bool = False) -> dict:
    out = {
        "waiting": sum(1 for g in groups if bool(g.get("is_waiting_our_answer"))),
        "our_turn": sum(
            1
            for g in groups
            if int(g.get("last_from_peer") or 0) == 0
            and not bool(g.get("is_waiting_our_answer"))
        ),
        "unread": sum(1 for g in groups if int(g.get("unread_count") or 0) > 0),
        "groups": sum(1 for g in groups if int(g.get("is_group") or 0) == 1),
        "muted": sum(1 for g in groups if int(g.get("muted") or 0) == 1),
    }
    hot_sla = sum(1 for g in groups if _is_hot_sla_row(g))
    ghosting_rescue = sum(1 for g in groups if bool(g.get("is_ghosting_rescue")))
    if include_ai_counts or hot_sla > 0:
        out["hot_sla"] = hot_sla
    if include_ai_counts or ghosting_rescue > 0:
        out["ghosting_rescue"] = ghosting_rescue
    return out


def _matches_grouped_chips(row: dict, chips: set[str]) -> bool:
    if "waiting" in chips and not bool(row.get("is_waiting_our_answer")):
        return False
    if "our_turn" in chips and (
        int(row.get("last_from_peer") or 0) != 0
        or bool(row.get("is_waiting_our_answer"))
    ):
        return False
    rem_chips = chips - {"waiting", "our_turn"}
    if rem_chips:
        return _matches_chips(row, rem_chips)
    return True


def list_unified_inbox(
    conn,
    account_id: int | None = None,
    q: str = "",
    chip: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    with_counts: bool = False,
    crm_only: bool = True,
    limit: int | None = None,
) -> list | dict:
    filter_acc_id = (
        int(account_id)
        if (account_id is not None and int(account_id) != 0)
        else None
    )
    if filter_acc_id is not None:
        acc_exists = conn.execute(
            "SELECT id FROM accounts WHERE id = ?",
            (filter_acc_id,),
        ).fetchone()
        if acc_exists is None:
            raise LookupError("account")

    has_q = bool((q or "").strip())
    has_provider = bool((provider or "").strip())
    has_status = bool((status or "").strip())
    is_unfiltered_workspace = (
        filter_acc_id is None
        and not has_q
        and not has_provider
        and not has_status
    )

    all_scope_rows = _query_inbox_rows(
        conn,
        account_id=None,
        q="",
        provider=provider,
        status=status,
        crm_only=crm_only,
    )
    if has_q:
        q_matched_rows = _query_inbox_rows(
            conn,
            account_id=None,
            q=q,
            provider=provider,
            status=status,
            crm_only=crm_only,
        )
        q_matched_ids = {int(r["id"]) for r in q_matched_rows}
    else:
        q_matched_rows = all_scope_rows
        q_matched_ids = None

    raw_rows_for_counts = (
        [
            r
            for r in q_matched_rows
            if int(r.get("account_id") or 0) == filter_acc_id
        ]
        if filter_acc_id is not None
        else q_matched_rows
    )
    raw_counts = compute_inbox_counts(raw_rows_for_counts)

    if is_unfiltered_workspace:
        workspace_rows = all_scope_rows
    else:
        workspace_rows = _query_inbox_rows(
            conn, account_id=None, crm_only=crm_only
        )
    workspace_total = len(workspace_rows)

    account_health_by_id: dict[int, str] = {}
    for arow in conn.execute("SELECT id, health FROM accounts").fetchall():
        account_health_by_id[int(arow["id"])] = (
            str(arow["health"]).strip() if arow["health"] else "active"
        )

    lead_ids = sorted(
        {
            int(r["lead_id"])
            for r in all_scope_rows
            if r.get("lead_id") is not None
        }
    )
    leads_by_id: dict[int, dict] = {}
    for start in range(0, len(lead_ids), 400):
        chunk = lead_ids[start : start + 400]
        ph = ",".join("?" for _ in chunk)
        for lrow in conn.execute(
            f"""
            SELECT id, status, amount, company, niche, airtable_status, airtable_record_id
            FROM leads
            WHERE id IN ({ph})
            """,
            chunk,
        ).fetchall():
            leads_by_id[int(lrow["id"])] = as_dict(lrow)

    at_base_id: str | None = None

    groups_by_key: dict[tuple, list[dict]] = {}
    for r in all_scope_rows:
        groups_by_key.setdefault(_unified_group_key(r), []).append(r)

    if is_unfiltered_workspace:
        grouped_total = len(groups_by_key)
    else:
        grouped_total = len({_unified_group_key(r) for r in workspace_rows})

    grouped_rows: list[dict] = []
    for grp_rows in groups_by_key.values():
        if q_matched_ids is not None and not any(
            int(r["id"]) in q_matched_ids for r in grp_rows
        ):
            continue
        if filter_acc_id is not None and not any(
            int(r.get("account_id") or 0) == filter_acc_id for r in grp_rows
        ):
            continue

        group_lead_id = next(
            (int(r["lead_id"]) for r in grp_rows if r.get("lead_id") is not None),
            None,
        )
        lead_meta = (
            leads_by_id.get(group_lead_id)
            if group_lead_id is not None
            else None
        )
        eff_lead_status_from_db = (
            lead_meta.get("status") if lead_meta is not None else None
        )
        eff_at_status_from_db = (
            lead_meta.get("airtable_status") if lead_meta is not None else None
        )

        peers_with_waiting: list[tuple[dict, bool]] = []
        for r in grp_rows:
            eff_lstatus = eff_lead_status_from_db or r.get("lead_status")
            peer_waiting = is_waiting_our_answer(
                r.get("last_from_peer"), eff_lstatus, eff_at_status_from_db
            )
            peers_with_waiting.append((r, bool(peer_waiting)))

        peers_with_waiting.sort(
            key=lambda pair: _unified_row_sort_key(
                pair[0], waiting=pair[1]
            ),
            reverse=True,
        )

        primary_row, _ = peers_with_waiting[0]
        primary_id = int(primary_row["id"])
        peer_dialogs = [
            {
                "dialog_id": int(r["id"]),
                "account_id": int(r["account_id"]),
                "account_username": clean_tg_username(r.get("account_username")) or None,
                "account_name": r.get("account_name"),
                "account_health": account_health_by_id.get(
                    int(r["account_id"]), "active"
                ),
                "last_message_at": r.get("last_message_at"),
                "last_from_peer": int(r.get("last_from_peer") or 0),
                "unread_count": int(r.get("unread_count") or 0),
                "read_outbox_max_id": int(r.get("read_outbox_max_id") or 0),
                "last_message_is_read": bool(r.get("last_message_is_read")),
                "is_waiting_our_answer": bool(w),
                "ai_intent": r.get("ai_intent"),
                "sla_level": r.get("sla_level") or "none",
                "sla_wait_minutes": r.get("sla_wait_minutes"),
                "is_ghosting_rescue": bool(r.get("is_ghosting_rescue")),
            }
            for r, w in peers_with_waiting
        ]

        grouped = dict(primary_row)
        grouped["id"] = primary_id
        grouped["dialog_id"] = primary_id
        grouped["primary_dialog_id"] = primary_id
        grouped["unread_count"] = sum(
            int(p["unread_count"] or 0) for p in peer_dialogs
        )
        grouped["read_outbox_max_id"] = int(primary_row.get("read_outbox_max_id") or 0)
        grouped["last_message_is_read"] = bool(primary_row.get("last_message_is_read"))
        grouped["is_waiting_our_answer"] = any(
            bool(p["is_waiting_our_answer"]) for p in peer_dialogs
        )
        grouped["ai_intent"] = primary_row.get("ai_intent") or next(
            (r.get("ai_intent") for r in grp_rows if r.get("ai_intent")), None
        )
        worst_sla = max(
            (str(r.get("sla_level") or "none") for r in grp_rows),
            key=lambda lv: _SLA_LEVEL_RANK.get(lv, 0),
            default="none",
        )
        grouped["sla_level"] = worst_sla
        wait_vals = [
            float(r["sla_wait_minutes"])
            for r in grp_rows
            if r.get("sla_wait_minutes") is not None
        ]
        grouped["sla_wait_minutes"] = max(wait_vals) if wait_vals else None
        grouped["is_ghosting_rescue"] = (
            not grouped["is_waiting_our_answer"]
            and str(eff_lead_status_from_db or "").strip().lower()
            not in ("won", "lost", "call_booked", "call_scheduled")
            and str(eff_at_status_from_db or "").strip().lower()
            not in ("signed", "cancelled", "closed won", "closed lost", "call scheduled", "call booked")
            and any(bool(r.get("is_ghosting_rescue")) for r in grp_rows)
        )
        grouped["peer_dialogs"] = peer_dialogs

        if lead_meta is not None:
            lstatus = lead_meta.get("status")
            rec_id = str(lead_meta.get("airtable_record_id") or "").strip()
            grouped["lead_id"] = int(lead_meta["id"])
            grouped["lead_status"] = lstatus
            grouped["lead_amount"] = int(lead_meta.get("amount") or 0)
            grouped["lead_company"] = lead_meta.get("company") or None
            grouped["lead_niche"] = lead_meta.get("niche") or None
            grouped["lead_airtable_status"] = (
                lead_meta.get("airtable_status")
                or (status_to_airtable(lstatus) if lstatus else None)
            )
            grouped["lead_airtable_url"] = (
                f"https://airtable.com/{at_base_id}/{rec_id}"
                if (at_base_id and rec_id)
                else None
            )
        else:
            grouped["lead_status"] = primary_row.get("lead_status")
            grouped["lead_amount"] = None
            grouped["lead_company"] = None
            grouped["lead_niche"] = None
            grouped["lead_airtable_status"] = None
            grouped["lead_airtable_url"] = None

        grouped_rows.append(grouped)

    grouped_rows.sort(key=_unified_row_sort_key, reverse=True)
    grouped_counts = _compute_grouped_inbox_counts(grouped_rows)

    chips = {c.strip().lower() for c in (chip or "").split(",") if c.strip()}
    if chips:
        filtered = [
            g for g in grouped_rows if _matches_grouped_chips(g, chips)
        ]
    else:
        filtered = grouped_rows

    if limit is not None:
        lim = int(limit)
        capped = filtered if lim <= 0 else filtered[:lim]
    else:
        has_explicit_filter = bool(
            chips
            or has_q
            or has_provider
            or has_status
            or crm_only
        )
        if has_explicit_filter:
            cap = 2000
        else:
            cap = 60 if filter_acc_id is None else 30
        capped = filtered[:cap]

    if with_counts:
        return {
            "dialogs": capped,
            "items": capped,
            "counts": grouped_counts,
            "raw_counts": raw_counts,
            "workspace_total_dialogs": workspace_total,
            "total_dialogs": workspace_total,
            "grouped_total_leads": grouped_total,
        }
    res = InboxResultList(
        capped,
        counts=grouped_counts,
        workspace_total_dialogs=workspace_total,
    )
    res.raw_counts = raw_counts
    res.grouped_total_leads = grouped_total
    return res


def _load_dialog_public(conn, dialog_id: int) -> dict:
    row = conn.execute(
        f"{_INBOX_SELECT_SQL} WHERE d.id = ?",
        (int(dialog_id),),
    ).fetchone()
    if row is None:
        raise LookupError("dialog")
    out = _public(row)
    _resolve_missing_lead_status_by_phone(conn, [out])
    _attach_last_message_is_read(conn, [out])
    _attach_ai_inbox_signals(conn, [out])
    _attach_avatar_cache_flags([out])
    return out


def mark_dialog_unread(conn, dialog_id: int) -> dict:
    did = int(dialog_id)
    existing = conn.execute("SELECT id, account_id FROM dialogs WHERE id = ?", (did,)).fetchone()
    if existing is None:
        raise LookupError("dialog")
    now = utc_now()
    conn.execute(
        """
        UPDATE dialogs
        SET unread_count = MAX(1, COALESCE(unread_count, 0)),
            last_from_peer = 1,
            updated_at = ?
        WHERE id = ?
        """,
        (now, did),
    )
    conn.commit()
    out = _load_dialog_public(conn, did)
    out["counts"] = get_inbox_counts(conn, account_id=out["account_id"])
    out["all_counts"] = get_inbox_counts(conn, account_id=0)
    return out


def mark_dialog_read(conn, dialog_id: int) -> dict:
    did = int(dialog_id)
    ensure_dialog_notify_columns(conn)
    existing = conn.execute("SELECT * FROM dialogs WHERE id = ?", (did,)).fetchone()
    if existing is None:
        raise LookupError("dialog")
    _advance_dialog_read_state(conn, existing, utc_now(), max_id=None, force_bump_turn=True)
    conn.commit()
    out = _load_dialog_public(conn, did)
    out["counts"] = get_inbox_counts(conn, account_id=out["account_id"])
    out["all_counts"] = get_inbox_counts(conn, account_id=0)
    return out


def open_dialog_by_lead(
    conn,
    lead_id: int | None = None,
    account_id: int | None = None,
    telegram_user_id: int | None = None,
    username: str | None = None,
    phone: str | None = None,
    name: str | None = None,
) -> dict:
    now = utc_now()
    explicit_acc_id = int(account_id) if (account_id is not None and int(account_id) > 0) else None
    explicit_acc = None
    if explicit_acc_id is not None:
        acc_check = conn.execute("SELECT * FROM accounts WHERE id = ?", (explicit_acc_id,)).fetchone()
        if acc_check is None:
            raise LookupError("account")
        explicit_acc = as_dict(acc_check)

    clean_user = _clean_tg_username_display(username)
    lookup_user = clean_tg_username_lookup(username)
    clean_phone = str(phone).strip() if phone and str(phone).strip() else None
    clean_tg_id = (
        int(telegram_user_id)
        if telegram_user_id is not None and str(telegram_user_id).strip() != ""
        else None
    )
    clean_name = str(name).strip() if name and str(name).strip() else None

    lead_row = None
    if lead_id is not None and int(lead_id) > 0:
        lead_row = conn.execute("SELECT * FROM leads WHERE id = ?", (int(lead_id),)).fetchone()
    if lead_row is None and clean_tg_id is not None:
        lead_row = conn.execute(
            "SELECT * FROM leads WHERE telegram_user_id = ? ORDER BY id LIMIT 1",
            (clean_tg_id,),
        ).fetchone()
    if lead_row is None and lookup_user:
        lead_row = conn.execute(
            f"SELECT * FROM leads WHERE username IS NOT NULL AND {_sql_norm_uname_expr('username')} = ? ORDER BY id LIMIT 1",
            (lookup_user,),
        ).fetchone()
    if lead_row is None and clean_phone:
        lead_row = conn.execute(
            "SELECT * FROM leads WHERE phone = ? ORDER BY id LIMIT 1",
            (clean_phone,),
        ).fetchone()
        if lead_row is None:
            p_digits = re.sub(r"\D", "", clean_phone)
            if len(p_digits) >= 7:
                p_peer_id = int(p_digits[-15:])
                lead_row = conn.execute(
                    "SELECT * FROM leads WHERE telegram_user_id = ? OR phone = ? OR phone = ? ORDER BY id LIMIT 1",
                    (p_peer_id, p_digits[-15:], f"+{p_digits[-15:]}"),
                ).fetchone()

    if lead_row is not None:
        lead = as_dict(lead_row)
        lid = int(lead["id"])
        if clean_tg_id is not None and not lead.get("telegram_user_id"):
            lead["telegram_user_id"] = clean_tg_id
        if clean_user and not lead.get("username"):
            lead["username"] = clean_user
        if clean_phone and not lead.get("phone"):
            lead["phone"] = clean_phone
        if clean_name and not lead.get("name"):
            lead["name"] = clean_name
    elif any((clean_tg_id is not None, clean_user, clean_phone, clean_name)):
        lead = {
            "id": None,
            "account_id": explicit_acc_id,
            "telegram_user_id": clean_tg_id,
            "username": clean_user,
            "phone": clean_phone,
            "name": clean_name,
            "provider": "telegram",
            "dialog_id": None,
            "note": None,
            "description": None,
        }
        lid = None
    else:
        raise LookupError("lead")

    lead_provider = (lead.get("provider") or "telegram").strip().lower()
    lead_phone = (lead.get("phone") or "").strip() or None
    phone_digits = re.sub(r"\D", "", lead_phone or "")
    wa_peer_id = int(phone_digits[-15:]) if (phone_digits and len(phone_digits) >= 7) else None

    if explicit_acc is not None:
        wanted_provider = (explicit_acc.get("provider") or "telegram").strip().lower()
    else:
        wanted_provider = lead_provider

    # 1. Try existing dialog on requested account (or any account if not specified)
    existing_dlg = None
    match_lid = lid if lid is not None else -1
    lead_uname_lookup = clean_tg_username_lookup(lead.get("username")) or None
    d_uname_expr = _sql_norm_uname_expr("d.username")
    if explicit_acc_id is not None:
        existing_dlg = conn.execute(
            f"""
            SELECT d.*,
                   COALESCE(d.provider, a.provider, 'telegram') AS provider,
                   d.phone AS phone,
                   a.phone AS account_phone,
                   COALESCE(a.telegram_name, a.telegram_username, a.phone) AS account_name,
                   a.telegram_username AS account_username
            FROM dialogs d
            JOIN accounts a ON a.id = d.account_id
            WHERE d.account_id = ?
              AND d.peer_type = 'user'
              AND (
                  d.lead_id = ?
                  OR (? IS NOT NULL AND d.peer_id = ?)
                  OR (? IS NOT NULL AND d.peer_id = ?)
                  OR (? IS NOT NULL AND d.phone IS NOT NULL AND d.phone = ?)
                  OR (? IS NOT NULL AND d.username IS NOT NULL AND {d_uname_expr} = ?)
              )
            ORDER BY d.id LIMIT 1
            """,
            (
                explicit_acc_id,
                match_lid,
                lead.get("telegram_user_id"),
                lead.get("telegram_user_id"),
                wa_peer_id,
                wa_peer_id,
                lead_phone,
                lead_phone,
                lead_uname_lookup,
                lead_uname_lookup,
            ),
        ).fetchone()
    else:
        existing_dlg = conn.execute(
            f"""
            SELECT d.*,
                   COALESCE(d.provider, a.provider, 'telegram') AS provider,
                   d.phone AS phone,
                   a.phone AS account_phone,
                   COALESCE(a.telegram_name, a.telegram_username, a.phone) AS account_name,
                   a.telegram_username AS account_username
            FROM dialogs d
            JOIN accounts a ON a.id = d.account_id
            WHERE d.peer_type = 'user'
              AND COALESCE(d.provider, a.provider, 'telegram') = ?
              AND (
                  d.id = ?
                  OR d.lead_id = ?
                  OR (? IS NOT NULL AND d.peer_id = ?)
                  OR (? IS NOT NULL AND d.peer_id = ?)
                  OR (? IS NOT NULL AND d.phone IS NOT NULL AND d.phone = ?)
                  OR (? IS NOT NULL AND d.username IS NOT NULL AND {d_uname_expr} = ?)
              )
            ORDER BY (d.lead_id = ?) DESC, d.id LIMIT 1
            """,
            (
                wanted_provider,
                lead.get("dialog_id") or -1,
                match_lid,
                lead.get("telegram_user_id"),
                lead.get("telegram_user_id"),
                wa_peer_id,
                wa_peer_id,
                lead_phone,
                lead_phone,
                lead_uname_lookup,
                lead_uname_lookup,
                match_lid,
            ),
        ).fetchone()

    if existing_dlg is not None:
        dlg_id = int(existing_dlg["id"])
        conn.execute(
            """
            UPDATE dialogs
            SET lead_id = COALESCE(?, lead_id),
                phone = COALESCE(phone, ?),
                provider = COALESCE(provider, ?)
            WHERE id = ?
            """,
            (lid, lead_phone, wanted_provider, dlg_id),
        )
        if lid is not None:
            conn.execute("UPDATE leads SET dialog_id = ? WHERE id = ?", (dlg_id, lid))
        conn.commit()
        refreshed = conn.execute(
            """
            SELECT d.*,
                   COALESCE(d.provider, a.provider, 'telegram') AS provider,
                   d.phone AS phone,
                   a.phone AS account_phone,
                   COALESCE(a.telegram_name, a.telegram_username, a.phone) AS account_name,
                   a.telegram_username AS account_username
            FROM dialogs d
            JOIN accounts a ON a.id = d.account_id
            WHERE d.id = ?
            """,
            (dlg_id,),
        ).fetchone()
        return _public(refreshed)

    # 2. Determine target account for creating a new dialog
    target_acc_id = explicit_acc_id
    if target_acc_id is None and lead.get("account_id"):
        acc_row = conn.execute(
            "SELECT * FROM accounts WHERE id = ? AND status = 'connected'",
            (int(lead["account_id"]),),
        ).fetchone()
        if acc_row:
            target_acc_id = int(acc_row["id"])
    if target_acc_id is None:
        acc_row = conn.execute(
            "SELECT id FROM accounts WHERE status = 'connected' AND COALESCE(provider, 'telegram') = ? ORDER BY id LIMIT 1",
            (wanted_provider,),
        ).fetchone()
        if acc_row:
            target_acc_id = int(acc_row["id"])
    if target_acc_id is None:
        acc_row = conn.execute(
            "SELECT id FROM accounts WHERE COALESCE(provider, 'telegram') = ? ORDER BY id LIMIT 1",
            (wanted_provider,),
        ).fetchone()
        if acc_row:
            target_acc_id = int(acc_row["id"])
    if target_acc_id is None:
        acc_row = conn.execute(
            "SELECT id FROM accounts WHERE status = 'connected' ORDER BY id LIMIT 1"
        ).fetchone()
        if acc_row:
            target_acc_id = int(acc_row["id"])
    if target_acc_id is None:
        acc_row = conn.execute("SELECT id FROM accounts ORDER BY id LIMIT 1").fetchone()
        if acc_row:
            target_acc_id = int(acc_row["id"])
    if target_acc_id is None:
        raise ValueError("Подключите хотя бы один Telegram-аккаунт для открытия чата")

    acc_provider = _account_provider(conn, target_acc_id)
    is_whatsapp = (wanted_provider == "whatsapp" or acc_provider == "whatsapp")
    dialog_provider = "whatsapp" if is_whatsapp else "telegram"

    fallback_synth = 900000 + (lid if lid is not None else (abs(hash(clean_user or clean_phone or clean_name or "0")) % 99999 + 1))
    if dialog_provider == "whatsapp":
        if wa_peer_id is not None:
            peer_id = wa_peer_id
        elif lead.get("telegram_user_id"):
            peer_id = int(lead["telegram_user_id"])
        else:
            peer_id = fallback_synth
    else:
        peer_id = int(lead.get("telegram_user_id") or wa_peer_id or fallback_synth)

    username = _clean_tg_username_display(lead.get("username"))
    title = (lead.get("name") or "").strip() or username or lead_phone or (f"Лид #{lid}" if lid is not None else "Контакт")
    preview = (lead.get("note") or lead.get("description") or "Контакт из CRM · готов к диалогу")[:120]

    conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, phone, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, created_at, updated_at
        ) VALUES (?, 'user', ?, ?, ?, ?, ?, 0, 0, ?, ?, 0, 0, ?, ?, ?)
        ON CONFLICT(account_id, peer_type, peer_id) DO UPDATE SET
            username = COALESCE(excluded.username, dialogs.username),
            title = CASE WHEN dialogs.title IS NULL OR dialogs.title = '' THEN excluded.title ELSE dialogs.title END,
            phone = COALESCE(excluded.phone, dialogs.phone),
            provider = COALESCE(excluded.provider, dialogs.provider),
            lead_id = COALESCE(excluded.lead_id, dialogs.lead_id),
            updated_at = excluded.updated_at
        """,
        (target_acc_id, peer_id, username, title, lead_phone, dialog_provider, now, preview, lid, now, now),
    )
    created_row = conn.execute(
        """
        SELECT d.*,
               COALESCE(d.provider, a.provider, 'telegram') AS provider,
               d.phone AS phone,
               a.phone AS account_phone,
               COALESCE(a.telegram_name, a.telegram_username, a.phone) AS account_name,
               a.telegram_username AS account_username
        FROM dialogs d
        JOIN accounts a ON a.id = d.account_id
        WHERE d.account_id = ? AND d.peer_type = 'user' AND d.peer_id = ?
        """,
        (target_acc_id, peer_id),
    ).fetchone()
    dlg_id = int(created_row["id"])
    if lid is not None:
        try:
            conn.execute(
                """
                UPDATE leads
                SET dialog_id = ?,
                    account_id = COALESCE(account_id, ?),
                    telegram_user_id = COALESCE(telegram_user_id, ?),
                    provider = COALESCE(provider, ?),
                    updated_at = ?
                WHERE id = ?
                """,
                (dlg_id, target_acc_id, peer_id, dialog_provider, now, lid),
            )
        except sqlite3.IntegrityError:
            conn.execute(
                "UPDATE leads SET dialog_id = ?, updated_at = ? WHERE id = ?",
                (dlg_id, now, lid),
            )
    conn.commit()
    return _public(created_row)


def list_messages(
    conn,
    dialog_id: int,
    limit: int | None = None,
    *,
    before_id: int | None = None,
    q: str | None = None,
) -> list:
    _ensure_v7_message_columns(conn)
    dialog = conn.execute(
        "SELECT * FROM dialogs WHERE id = ?",
        (dialog_id,),
    ).fetchone()
    if dialog is None:
        raise LookupError("dialog")
    dialog_dict = as_dict(dialog)
    read_outbox_max_id = int(dialog_dict.get("read_outbox_max_id") or 0)
    dlg_account_id = dialog_dict.get("account_id")
    acc_uname: str | None = None
    acc_name: str | None = None
    if dlg_account_id is not None:
        acc_row = conn.execute(
            "SELECT telegram_username, telegram_name, phone FROM accounts WHERE id = ?",
            (int(dlg_account_id),),
        ).fetchone()
        if acc_row is not None:
            acc_uname = clean_tg_username(acc_row["telegram_username"]) or None
            acc_name = (
                acc_row["telegram_name"]
                or acc_row["telegram_username"]
                or acc_row["phone"]
                or None
            )

    clauses = ["dialog_id = ?"]
    params: list = [dialog_id]

    clean_q = str(q or "").strip()
    if clean_q:
        like_pat = f"%{clean_q.casefold()}%"
        clauses.append(
            "deleted_at IS NULL AND (lower(COALESCE(text, '')) LIKE ? OR lower(COALESCE(transcript_text, '')) LIKE ? OR lower(COALESCE(media_filename, '')) LIKE ?)"
        )
        params.extend([like_pat, like_pat, like_pat])

    if before_id is not None:
        bid = int(before_id)
        anchor = conn.execute(
            "SELECT id, sent_at FROM messages WHERE dialog_id = ? AND (id = ? OR telegram_message_id = ?) LIMIT 1",
            (dialog_id, bid, bid),
        ).fetchone()
        if anchor is not None:
            clauses.append(
                "(REPLACE(COALESCE(sent_at, ''), ' ', 'T') < REPLACE(COALESCE(?, ''), ' ', 'T') "
                "OR (REPLACE(COALESCE(sent_at, ''), ' ', 'T') = REPLACE(COALESCE(?, ''), ' ', 'T') AND id < ?))"
            )
            params.extend([anchor["sent_at"], anchor["sent_at"], int(anchor["id"])])
        else:
            clauses.append("id < ?")
            params.append(bid)

    where_sql = " AND ".join(clauses)
    if limit is None:
        rows = conn.execute(
            f"""
            SELECT * FROM messages
            WHERE {where_sql}
            ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T'), id
            """,
            params,
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT * FROM (
                SELECT * FROM messages
                WHERE {where_sql}
                ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC, id DESC
                LIMIT ?
            ) ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T'), id
            """,
            [*params, int(limit)],
        ).fetchall()

    out = [_public_message(row) for row in rows]

    if before_id is None and not clean_q:
        snap_preview = str(dialog["last_message_preview"] or "")
        snap_at = str(dialog["last_message_at"] or "")
        if is_newer_dialog_snapshot_unbacked(
            snap_preview,
            snap_at,
            dialog["last_from_peer"],
            out[-1].get("text") if out else "",
            out[-1].get("sent_at") if out else "",
            out[-1].get("direction") if out else "",
        ):
            out.append(
                {
                    "id": -int(dialog_id),
                    "dialog_id": int(dialog_id),
                    "telegram_message_id": None,
                    "direction": "in" if int(dialog["last_from_peer"] or 0) else "out",
                    "text": snap_preview,
                    "formatted_html": render_formatted_html(snap_preview, None),
                    "sent_at": snap_at,
                    "is_snapshot_preview": True,
                    "media_url": None,
                    "media_type": None,
                    "reactions": [],
                    "is_pinned": False,
                    "media_meta": None,
                }
            )
    if limit is not None:
        cap = max(0, int(limit))
        out = out[-cap:] if cap > 0 else []
    last_in_idx = max(
        (i for i, m in enumerate(out) if m.get("direction") == "in"),
        default=-1,
    )
    for idx, m in enumerate(out):
        m["account_id"] = int(dlg_account_id) if dlg_account_id is not None else None
        m["account_username"] = acc_uname
        m["account_name"] = acc_name
        if m.get("direction") == "out":
            tg_id = int(m.get("telegram_message_id") or 0)
            read_by_outbox = bool(
                read_outbox_max_id > 0 and tg_id > 0 and tg_id <= read_outbox_max_id
            )
            read_by_later_reply = bool(last_in_idx > idx)
            real_read_at = m.get("read_at") or None
            m["read_at"] = real_read_at
            m["is_read"] = bool(real_read_at or read_by_outbox or read_by_later_reply)
        else:
            m["is_read"] = True
    return out


def _cache_messages(conn, dialog_id: int, items: list, *, skip_reply_stop: bool = False) -> None:
    now = utc_now()
    _ensure_v7_message_columns(conn)
    normalized = [_normalize_message(item, now) for item in items]
    extra_by_mid = {
        int(item["telegram_message_id"]): {
            "media_meta_json": _extract_media_meta_json(item),
            "forwarded_from": str(item.get("forwarded_from") or "").strip() or None,
            "scheduled_at": str(item.get("scheduled_at") or item.get("schedule_date") or "").strip() or None,
        }
        for item in items
        if isinstance(item, dict) and item.get("telegram_message_id") is not None
    }
    try:
        for (
            message_id,
            direction,
            text,
            sent_at,
            reply_to,
            media_url,
            media_type,
            media_mime,
            media_filename,
            media_duration,
            entities_json,
            formatted_html,
            edited_at,
        ) in normalized:
            extra = extra_by_mid.get(int(message_id), {})
            conn.execute(
                """
                INSERT INTO messages (
                    dialog_id, telegram_message_id, direction, text, media_url,
                    media_type, media_mime, media_filename, media_duration, media_meta_json,
                    forwarded_from, scheduled_at,
                    entities_json, formatted_html, edited_at,
                    sent_at, reply_to_telegram_message_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dialog_id, telegram_message_id) DO UPDATE SET
                    direction = excluded.direction,
                    text = excluded.text,
                    formatted_html = excluded.formatted_html,
                    entities_json = excluded.entities_json,
                    edited_at = COALESCE(excluded.edited_at, messages.edited_at),
                    media_type = COALESCE(excluded.media_type, messages.media_type),
                    media_url = COALESCE(excluded.media_url, messages.media_url),
                    media_mime = COALESCE(excluded.media_mime, messages.media_mime),
                    media_duration = COALESCE(excluded.media_duration, messages.media_duration),
                    media_filename = COALESCE(excluded.media_filename, messages.media_filename),
                    media_meta_json = COALESCE(excluded.media_meta_json, messages.media_meta_json),
                    forwarded_from = COALESCE(excluded.forwarded_from, messages.forwarded_from),
                    scheduled_at = COALESCE(excluded.scheduled_at, messages.scheduled_at),
                    sent_at = excluded.sent_at,
                    reply_to_telegram_message_id = excluded.reply_to_telegram_message_id,
                    updated_at = excluded.updated_at
                """,
                (
                    dialog_id,
                    message_id,
                    direction,
                    text,
                    media_url,
                    media_type,
                    media_mime,
                    media_filename,
                    media_duration,
                    extra.get("media_meta_json"),
                    extra.get("forwarded_from"),
                    extra.get("scheduled_at"),
                    entities_json,
                    formatted_html,
                    edited_at,
                    sent_at,
                    reply_to,
                    now,
                    now,
                ),
            )
        if normalized:
            ensure_dialog_notify_columns(conn)
            prev_dlg = conn.execute(
                "SELECT * FROM dialogs WHERE id = ?", (dialog_id,)
            ).fetchone()
            latest = max(normalized, key=lambda m: (_norm_ts(m[3]), int(m[0] or 0)))
            (
                latest_mid,
                last_dir,
                last_text,
                last_at,
                _,
                _,
                last_media_type,
                _,
                last_media_filename,
                _,
                _,
                _,
                _,
            ) = latest
            last_preview = _media_preview_label(
                last_media_type, last_text, last_media_filename
            )
            prev_ts = _norm_ts(prev_dlg["last_message_at"]) if prev_dlg else ""
            batch_ts = _norm_ts(last_at)
            db_latest = conn.execute(
                """
                SELECT direction, sent_at FROM messages
                WHERE dialog_id = ?
                ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC,
                         COALESCE(telegram_message_id, 0) DESC,
                         id DESC
                LIMIT 1
                """,
                (dialog_id,),
            ).fetchone()
            db_has_newer_out = bool(
                db_latest is not None
                and str(db_latest["direction"]) == "out"
                and (not batch_ts or _norm_ts(db_latest["sent_at"]) >= batch_ts)
            )
            if last_dir == "in":
                is_stale_against_out = bool(
                    prev_dlg is not None
                    and int(prev_dlg["last_from_peer"] or 0) == 0
                    and (not batch_ts or (prev_ts and batch_ts <= prev_ts))
                ) or db_has_newer_out
                if not is_stale_against_out:
                    if not prev_ts or not batch_ts or batch_ts >= prev_ts:
                        conn.execute(
                            """
                            UPDATE dialogs
                            SET last_from_peer = 1,
                                last_message_at = COALESCE(?, last_message_at),
                                last_message_preview = CASE WHEN ? != '' THEN ? ELSE last_message_preview END,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (last_at, last_preview, last_preview, now, dialog_id),
                        )
                    dlg_row = conn.execute(
                        "SELECT * FROM dialogs WHERE id = ?", (dialog_id,)
                    ).fetchone()
                    if dlg_row is not None and not skip_reply_stop:
                        row_is_bot = bool("is_bot" in dlg_row.keys() and dlg_row["is_bot"])
                        stop_outreach_on_reply(
                            conn,
                            account_id=int(dlg_row["account_id"]),
                            peer_id=int(dlg_row["peer_id"]),
                            username=dlg_row["username"],
                            phone=dlg_row["phone"],
                            lead_id=dlg_row["lead_id"],
                            preview=last_preview,
                            min_sent_at=last_at,
                            notify=False,
                            incoming_unread=False,
                            telegram_message_id=int(latest_mid) if latest_mid is not None else None,
                            incoming_sent_at=last_at,
                            source="cache_messages",
                            is_bot=row_is_bot,
                            direction="in",
                        )
            else:
                if not prev_ts or not batch_ts or prev_ts <= batch_ts:
                    conn.execute(
                        """
                        UPDATE dialogs
                        SET last_from_peer = 0,
                            unread_count = 0,
                            last_message_at = ?,
                            last_message_preview = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (last_at, last_preview, now, dialog_id),
                    )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise ValueError("Не удалось записать историю") from exc


def _normalize_message(item, now: str):
    if not isinstance(item, dict) or item.get("telegram_message_id") is None:
        raise GatewayError("История без номера сообщения")
    direction = item.get("direction") or "in"
    if direction not in ("in", "out"):
        raise GatewayError("Непонятное направление сообщения")
    text = item.get("text")
    if text is not None:
        text = str(text)
    sent_at = item.get("sent_at") or now
    reply = item.get("reply_to_telegram_message_id")
    media_url = item.get("media_url")
    media_type = item.get("media_type")
    media_mime = item.get("media_mime")
    media_filename = item.get("media_filename")
    media_duration = (
        int(item["media_duration"])
        if item.get("media_duration") is not None
        else None
    )
    raw_entities = (
        item.get("entities")
        if "entities" in item
        else item.get("entities_json")
    )
    if isinstance(raw_entities, list):
        entities_json = json.dumps(raw_entities, ensure_ascii=False) if raw_entities else None
    elif isinstance(raw_entities, str):
        entities_json = raw_entities.strip() or None
    else:
        entities_json = None
    formatted_html = item.get("formatted_html")
    if not formatted_html:
        formatted_html = render_formatted_html(
            text,
            raw_entities if isinstance(raw_entities, (list, str)) else entities_json,
        )
    edited_at = item.get("edited_at")
    return (
        int(item["telegram_message_id"]),
        direction,
        text,
        str(sent_at),
        int(reply) if reply else None,
        media_url,
        media_type,
        media_mime,
        media_filename,
        media_duration,
        entities_json,
        formatted_html,
        edited_at,
    )


async def get_thread(conn, dialog_id: int, gateway, limit: int = 50) -> list:
    with locked_conn(conn):
        dialog = conn.execute("SELECT * FROM dialogs WHERE id = ?", (dialog_id,)).fetchone()
        if dialog is None:
            raise LookupError("dialog")
        dialog = as_dict(dialog)
        if dialog["peer_type"] != "user" or int(dialog["is_group"] or 0):
            raise ValueError("Это не личный диалог")
        account = conn.execute(
            "SELECT * FROM accounts WHERE id = ?", (dialog["account_id"],)
        ).fetchone()
        if account is None:
            raise LookupError("account")
        account = as_dict(account)
        if account["status"] != "connected":
            raise ValueError("Аккаунт не подключён")
        cap = 50 if limit is None else max(1, min(int(limit), 50))
        account_health = str(account.get("health") or "active").strip().lower()
        if account_health in ("unauthorized", "banned"):
            return list_messages(conn, dialog_id, cap)
        peer_id = int(dialog["peer_id"])
    if _is_synthetic_peer_id(peer_id) and dialog.get("username") and hasattr(gateway, "search_dialogs"):
        try:
            found = await gateway.search_dialogs(
                account["session_path"], f"@{dialog['username']}", limit=1
            )
            if isinstance(found, list) and found and found[0].get("telegram_user_id"):
                real_id = int(found[0]["telegram_user_id"])
                if real_id != peer_id:
                    with locked_conn(conn):
                        try:
                            conn.execute(
                                "UPDATE dialogs SET peer_id = ?, updated_at = ? WHERE id = ?",
                                (real_id, utc_now(), dialog_id),
                            )
                            if dialog.get("lead_id"):
                                conn.execute(
                                    "UPDATE leads SET telegram_user_id = ?, updated_at = ? WHERE id = ?",
                                    (real_id, utc_now(), int(dialog["lead_id"])),
                                )
                            conn.commit()
                            peer_id = real_id
                        except sqlite3.IntegrityError:
                            conn.rollback()
        except Exception:
            pass
    if _is_synthetic_peer_id(peer_id) or gateway is None:
        with locked_conn(conn):
            return list_messages(conn, dialog_id, cap)
    fetch_peer_target = peer_id
    try:
        try:
            fetched = await gateway.fetch_messages(account["session_path"], peer_id, cap)
        except Exception as exc:
            uname = clean_tg_username_lookup(dialog.get("username"))
            if uname and "could not find the input entity" in str(exc).casefold():
                fetch_peer_target = f"@{uname}"
                fetched = await gateway.fetch_messages(
                    account["session_path"], fetch_peer_target, cap
                )
            else:
                raise
    except Exception:
        with locked_conn(conn):
            cached = list_messages(conn, dialog_id, cap)
        if cached:
            return cached
        raise
    if not isinstance(fetched, list):
        with locked_conn(conn):
            cached = list_messages(conn, dialog_id, cap)
        if cached:
            return cached
        raise GatewayError("История без списка")
    outbox_max: int | None = None
    if hasattr(gateway, "fetch_peer_read_outbox_max_id"):
        try:
            raw_outbox = await gateway.fetch_peer_read_outbox_max_id(
                account["session_path"], fetch_peer_target
            )
            if (
                isinstance(raw_outbox, int)
                and not isinstance(raw_outbox, bool)
                and raw_outbox > 0
            ):
                outbox_max = raw_outbox
        except Exception:
            outbox_max = None
    with locked_conn(conn):
        _cache_messages(conn, dialog_id, fetched[-cap:])
        if outbox_max is not None and outbox_max > 0:
            try:
                apply_read_outbox_update(
                    conn,
                    int(dialog["account_id"]),
                    int(peer_id),
                    int(outbox_max),
                )
            except Exception as exc:
                logger.debug("apply_read_outbox_update skipped in get_thread: %s", exc)
        return list_messages(conn, dialog_id, cap)


async def send_reply(
    conn,
    dialog_id: int,
    text: str,
    gateway,
    reply_to=None,
    schedule_date: str | None = None,
) -> dict:
    body = (text or "").strip()
    if not body:
        raise ValueError("Напишите сообщение")
    _ensure_v7_message_columns(conn)
    clean_schedule = str(schedule_date).strip() if schedule_date is not None and str(schedule_date).strip() else None
    dialog = conn.execute("SELECT * FROM dialogs WHERE id = ?", (dialog_id,)).fetchone()
    if dialog is None:
        raise LookupError("dialog")
    dialog = as_dict(dialog)
    account = conn.execute(
        "SELECT * FROM accounts WHERE id = ?", (dialog["account_id"],)
    ).fetchone()
    if account is None:
        raise LookupError("account")
    account = as_dict(account)
    if account["status"] != "connected":
        raise ValueError("Аккаунт не подключён")
    if gateway is None:
        from app.runtime_config import is_vps_runtime

        is_demo = str(account.get("session_path") or "").startswith("data/sessions/demo")
        if is_vps_runtime() and not is_demo:
            raise GatewayError("Шлюз отправки недоступен для живой сессии")
        next_row = conn.execute(
            "SELECT COALESCE(MAX(telegram_message_id), 9000) + 1 AS next_id FROM messages WHERE dialog_id = ?",
            (dialog_id,),
        ).fetchone()
        sent = {
            "telegram_message_id": int(next_row["next_id"]),
            "text": body,
            "sent_at": utc_now(),
            "schedule_date": clean_schedule,
        }
    else:
        peer_target = int(dialog["peer_id"])
        if _is_synthetic_peer_id(peer_target) and dialog.get("username"):
            if hasattr(gateway, "search_dialogs"):
                try:
                    found = await gateway.search_dialogs(
                        account["session_path"], f"@{dialog['username']}", limit=1
                    )
                    if isinstance(found, list) and found and found[0].get("telegram_user_id"):
                        real_id = int(found[0]["telegram_user_id"])
                        peer_target = real_id
                        try:
                            conn.execute(
                                "UPDATE dialogs SET peer_id = ?, updated_at = ? WHERE id = ?",
                                (real_id, utc_now(), dialog_id),
                            )
                            if dialog.get("lead_id"):
                                conn.execute(
                                    "UPDATE leads SET telegram_user_id = ?, updated_at = ? WHERE id = ?",
                                    (real_id, utc_now(), int(dialog["lead_id"])),
                                )
                            conn.commit()
                        except sqlite3.IntegrityError:
                            conn.rollback()
                except Exception as exc:
                    logger.debug("search_dialogs synthetic peer resolve skipped: %s", exc)
            if isinstance(peer_target, int) and _is_synthetic_peer_id(peer_target):
                peer_target = f"@{dialog['username']}"
        send_kwargs: dict = {}
        if clean_schedule is not None:
            try:
                sig_params = inspect.signature(gateway.send_message).parameters
                if "schedule_date" in sig_params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                ):
                    send_kwargs["schedule_date"] = clean_schedule
            except Exception as exc:
                logger.debug("send_message signature inspect skipped: %s", exc)
        try:
            sent = await gateway.send_message(
                account["session_path"], peer_target, body, reply_to, **send_kwargs
            )
        except Exception as exc:
            uname = str(dialog.get("username") or "").strip().lstrip("@")
            if (
                uname
                and peer_target != f"@{uname}"
                and "could not find the input entity" in str(exc).casefold()
            ):
                sent = await gateway.send_message(
                    account["session_path"], f"@{uname}", body, reply_to, **send_kwargs
                )
            else:
                raise
    if not isinstance(sent, dict) or sent.get("telegram_message_id") is None:
        raise GatewayError("Ответ без номера сообщения")
    now = utc_now()
    sent_at = sent.get("sent_at") or now
    scheduled_at = str(sent.get("schedule_date") or clean_schedule or "").strip() or None
    message_text = (sent.get("text") or body).strip() or body
    formatted_html = sent.get("formatted_html") or render_formatted_html(message_text, None)
    tg_mid = int(sent["telegram_message_id"])
    ext_mid = str(sent.get("external_message_id") or "").strip() or None
    existing_ext = (
        conn.execute(
            "SELECT * FROM messages WHERE dialog_id = ? AND external_message_id = ?",
            (int(dialog_id), ext_mid),
        ).fetchone()
        if ext_mid
        else None
    )
    if existing_ext is None:
        conn.execute(
            """
            INSERT INTO messages (
                dialog_id, telegram_message_id, external_message_id, direction, text, formatted_html,
                scheduled_at, sent_at, reply_to_telegram_message_id, created_at, updated_at
            ) VALUES (?, ?, ?, 'out', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dialog_id, telegram_message_id) DO UPDATE SET
                external_message_id = COALESCE(excluded.external_message_id, messages.external_message_id),
                direction = 'out',
                text = excluded.text,
                formatted_html = excluded.formatted_html,
                scheduled_at = COALESCE(excluded.scheduled_at, messages.scheduled_at),
                sent_at = excluded.sent_at,
                reply_to_telegram_message_id = COALESCE(excluded.reply_to_telegram_message_id, messages.reply_to_telegram_message_id),
                updated_at = excluded.updated_at
            """,
            (
                int(dialog_id),
                tg_mid,
                ext_mid,
                message_text,
                formatted_html,
                scheduled_at,
                sent_at,
                int(reply_to) if reply_to else None,
                now,
                now,
            ),
        )
    preview = message_text[:120]
    _mark_dialog_replied_out(conn, int(dialog_id), sent_at, preview, now)
    conn.commit()
    row = existing_ext or conn.execute(
        "SELECT * FROM messages WHERE dialog_id = ? AND telegram_message_id = ?",
        (int(dialog_id), tg_mid),
    ).fetchone()
    msg_out = _public_message(row)
    dlg_acc_id = dialog["account_id"] if dialog is not None else None
    msg_acc_uname = None
    msg_acc_name = None
    if dlg_acc_id is not None:
        acc_row = conn.execute(
            "SELECT telegram_username, telegram_name, phone FROM accounts WHERE id = ?",
            (int(dlg_acc_id),),
        ).fetchone()
        if acc_row is not None:
            msg_acc_uname = clean_tg_username(acc_row["telegram_username"]) or None
            msg_acc_name = (
                acc_row["telegram_name"]
                or acc_row["telegram_username"]
                or acc_row["phone"]
                or None
            )
    msg_out["account_id"] = int(dlg_acc_id) if dlg_acc_id is not None else None
    msg_out["account_username"] = msg_acc_uname
    msg_out["account_name"] = msg_acc_name
    return msg_out


async def edit_dialog_message(
    conn,
    dialog_id: int,
    telegram_message_id: int,
    text: str,
    gateway=None,
) -> dict:
    body = (text or "").strip()
    if not body:
        raise ValueError("Напишите сообщение")
    dialog = conn.execute("SELECT * FROM dialogs WHERE id = ?", (int(dialog_id),)).fetchone()
    if dialog is None:
        raise LookupError("dialog")
    dialog = as_dict(dialog)
    msg_row = conn.execute(
        """
        SELECT * FROM messages
        WHERE dialog_id = ? AND telegram_message_id = ?
        LIMIT 1
        """,
        (int(dialog_id), int(telegram_message_id)),
    ).fetchone()
    if msg_row is None:
        raise LookupError("message")
    msg = as_dict(msg_row)
    if msg.get("direction") != "out":
        raise ValueError("Можно редактировать только исходящие сообщения")

    now = utc_now()
    edited_at = now
    new_text = body

    if gateway is not None:
        account = conn.execute(
            "SELECT * FROM accounts WHERE id = ?", (dialog["account_id"],)
        ).fetchone()
        if account is None:
            raise LookupError("account")
        account = as_dict(account)
        if account["status"] != "connected":
            raise ValueError("Аккаунт не подключён")
        peer_target = int(dialog["peer_id"])
        if _is_synthetic_peer_id(peer_target) and dialog.get("username"):
            peer_target = f"@{dialog['username']}"
        try:
            res = await gateway.edit_message(
                account["session_path"],
                peer_target,
                int(telegram_message_id),
                body,
            )
        except Exception as exc:
            uname = str(dialog.get("username") or "").strip().lstrip("@")
            if (
                uname
                and peer_target != f"@{uname}"
                and "could not find the input entity" in str(exc).casefold()
            ):
                res = await gateway.edit_message(
                    account["session_path"],
                    f"@{uname}",
                    int(telegram_message_id),
                    body,
                )
            else:
                raise
        if isinstance(res, dict):
            if res.get("text"):
                new_text = str(res["text"]).strip() or body
            if res.get("edited_at"):
                edited_at = str(res["edited_at"])

    formatted_html = render_formatted_html(new_text, None)
    conn.execute(
        """
        UPDATE messages
        SET text = ?, formatted_html = ?, edited_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (new_text, formatted_html, edited_at, now, int(msg["id"])),
    )
    latest_row = conn.execute(
        """
        SELECT telegram_message_id FROM messages
        WHERE dialog_id = ?
        ORDER BY sent_at DESC, id DESC
        LIMIT 1
        """,
        (int(dialog_id),),
    ).fetchone()
    if latest_row is not None and int(latest_row["telegram_message_id"]) == int(telegram_message_id):
        preview = _media_preview_label(
            msg.get("media_type"), new_text, msg.get("media_filename")
        )
        conn.execute(
            """
            UPDATE dialogs
            SET last_message_preview = ?, updated_at = ?
            WHERE id = ?
            """,
            (preview, now, int(dialog_id)),
        )
    conn.commit()
    updated = conn.execute("SELECT * FROM messages WHERE id = ?", (int(msg["id"]),)).fetchone()
    return as_dict(updated)


async def send_dialog_media(
    conn,
    dialog_id: int,
    file_bytes: bytes,
    filename: str,
    mime_type: str = "",
    media_type: str = "document",
    caption: str = "",
    duration: int | None = None,
    reply_to=None,
    gateway=None,
    schedule_date: str | None = None,
) -> dict:
    if not file_bytes:
        raise ValueError("Пустой файл")
    _ensure_v7_message_columns(conn)
    clean_schedule = str(schedule_date).strip() if schedule_date is not None and str(schedule_date).strip() else None
    dialog = conn.execute("SELECT * FROM dialogs WHERE id = ?", (int(dialog_id),)).fetchone()
    if dialog is None:
        raise LookupError("dialog")
    dialog = as_dict(dialog)
    account = conn.execute(
        "SELECT * FROM accounts WHERE id = ?", (dialog["account_id"],)
    ).fetchone()
    if account is None:
        raise LookupError("account")
    account = as_dict(account)
    if account["status"] != "connected":
        raise ValueError("Аккаунт не подключён")

    clean_mime = (mime_type or "").strip()
    clean_mtype = (media_type or "").strip().lower()
    if clean_mtype not in ("voice", "video_note", "photo", "video", "audio", "document"):
        if clean_mime.startswith("image/"):
            clean_mtype = "photo"
        elif clean_mime.startswith("audio/ogg"):
            clean_mtype = "voice"
        elif clean_mime.startswith("audio/"):
            clean_mtype = "audio"
        elif clean_mime.startswith("video/"):
            clean_mtype = "video"
        else:
            clean_mtype = "document"

    safe_orig_name = Path(str(filename or "file").replace("\\", "/")).name or "file"
    ext = Path(safe_orig_name).suffix.lower()
    if clean_mime.lower() == "image/svg+xml" or ext == ".svg":
        clean_mtype = "document"
    allowed_exts = {
        ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif", ".svg",
        ".ogg", ".mp3", ".wav", ".m4a", ".aac", ".flac",
        ".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi",
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".rtf",
        ".odt", ".ods", ".odp", ".txt", ".csv", ".json", ".xml", ".md",
        ".zip", ".rar", ".7z", ".tar", ".gz", ".bin",
    }
    if not ext or ext not in allowed_exts:
        if clean_mtype == "voice":
            ext = ".ogg"
        elif clean_mtype == "photo":
            ext = ".jpg"
        elif clean_mtype in ("video", "video_note"):
            ext = ".mp4"
        else:
            ext = ".bin"

    payload_bytes = bytes(file_bytes)
    waveform: list[int] | None = None
    probed_dur: float | None = None

    if clean_mtype == "voice":
        try:
            transcoded = await asyncio.to_thread(
                transcode_voice_to_ogg_opus, payload_bytes, ext_hint=ext or ".webm"
            )
            payload_bytes = transcoded
            ext = ".ogg"
            clean_mime = "audio/ogg"
            stem = Path(safe_orig_name).stem or "voice"
            safe_orig_name = f"{stem}.ogg"
        except MediaPipelineError as exc:
            logger.warning("voice transcode fallback to raw bytes: %s", exc)
        try:
            waveform = await asyncio.to_thread(compute_audio_waveform, payload_bytes)
        except MediaPipelineError as exc:
            logger.debug("waveform skipped: %s", exc)
            waveform = None
        probed_dur = await asyncio.to_thread(probe_media_duration, payload_bytes, ext_hint=ext or ".ogg")
    elif clean_mtype == "video_note":
        try:
            transcoded_vn = await asyncio.to_thread(
                transcode_video_note_mp4, payload_bytes, ext_hint=ext or ".webm"
            )
            payload_bytes = transcoded_vn
            ext = ".mp4"
            clean_mime = "video/mp4"
            stem = Path(safe_orig_name).stem or "video_note"
            safe_orig_name = f"{stem}.mp4"
        except MediaPipelineError as exc:
            logger.warning("video_note transcode fallback to raw bytes: %s", exc)
        probed_dur = await asyncio.to_thread(probe_media_duration, payload_bytes, ext_hint=ext or ".mp4")
    elif clean_mtype in ("audio", "video") and duration is None:
        probed_dur = await asyncio.to_thread(probe_media_duration, payload_bytes, ext_hint=ext or ".bin")

    INBOX_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(payload_bytes).hexdigest()[:12]
    stored_filename = f"dlg{int(dialog_id)}_{digest}{ext}"
    dest_path = INBOX_MEDIA_DIR / stored_filename
    dest_path.write_bytes(payload_bytes)
    media_url = f"/media/inbox/{stored_filename}"

    clean_caption = (caption or "").strip()
    if duration is not None:
        clean_duration = int(duration)
    elif probed_dur is not None:
        clean_duration = max(1, int(round(probed_dur)))
    else:
        clean_duration = None

    media_meta: dict = {
        "filename": safe_orig_name,
        "mime_type": clean_mime or None,
    }
    if probed_dur is not None:
        media_meta["duration"] = probed_dur
    elif clean_duration is not None:
        media_meta["duration"] = clean_duration
    if waveform:
        media_meta["waveform"] = waveform
    media_meta_json = json.dumps(media_meta, ensure_ascii=False)

    transcript_text: str | None = None
    transcript_status: str | None = None
    transcript_engine: str | None = None
    if clean_mtype in ("voice", "video_note") and (
        (os.environ.get("GROQ_API_KEY") or "").strip()
        or (os.environ.get("OPENAI_API_KEY") or "").strip()
    ):
        stt = await asyncio.to_thread(
            transcribe_media_whisper, payload_bytes, filename=safe_orig_name
        )
        transcript_status = str(stt.get("status") or "").strip() or None
        transcript_engine = str(stt.get("engine") or "").strip() or None
        if stt.get("status") == "done" and stt.get("text") is not None:
            transcript_text = str(stt["text"]).strip()

    if gateway is None:
        next_row = conn.execute(
            "SELECT COALESCE(MAX(telegram_message_id), 9000) + 1 AS next_id FROM messages WHERE dialog_id = ?",
            (int(dialog_id),),
        ).fetchone()
        sent = {
            "telegram_message_id": int(next_row["next_id"]),
            "text": clean_caption,
            "media_type": clean_mtype,
            "media_duration": clean_duration,
            "sent_at": utc_now(),
            "schedule_date": clean_schedule,
        }
    else:
        peer_target = int(dialog["peer_id"])
        if _is_synthetic_peer_id(peer_target) and dialog.get("username"):
            peer_target = f"@{dialog['username']}"
        media_kwargs: dict = {
            "media_type": clean_mtype,
            "caption": clean_caption,
            "reply_to": reply_to,
            "duration": clean_duration,
        }
        try:
            sig_params = inspect.signature(gateway.send_media_message).parameters
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
            )
            if clean_schedule is not None and ("schedule_date" in sig_params or has_var_kw):
                media_kwargs["schedule_date"] = clean_schedule
            if safe_orig_name and ("filename" in sig_params or has_var_kw):
                media_kwargs["filename"] = safe_orig_name
        except Exception as exc:
            logger.debug("send_media_message signature inspect skipped: %s", exc)
        try:
            sent = await gateway.send_media_message(
                account["session_path"],
                peer_target,
                str(dest_path),
                **media_kwargs,
            )
        except Exception as exc:
            uname = str(dialog.get("username") or "").strip().lstrip("@")
            if (
                uname
                and peer_target != f"@{uname}"
                and "could not find the input entity" in str(exc).casefold()
            ):
                try:
                    sent = await gateway.send_media_message(
                        account["session_path"],
                        f"@{uname}",
                        str(dest_path),
                        **media_kwargs,
                    )
                except Exception:
                    dest_path.unlink(missing_ok=True)
                    raise
            else:
                logger.warning(
                    "send_dialog_media failed dialog=%s file=%s mtype=%s: %s",
                    dialog_id,
                    safe_orig_name,
                    clean_mtype,
                    exc,
                )
                dest_path.unlink(missing_ok=True)
                raise

    if not isinstance(sent, dict) or sent.get("telegram_message_id") is None:
        raise GatewayError("Ответ без номера сообщения")

    now = utc_now()
    sent_at = str(sent.get("sent_at") or now)
    scheduled_at = str(sent.get("schedule_date") or clean_schedule or "").strip() or None
    msg_text = str(sent.get("text") if sent.get("text") is not None else clean_caption)
    formatted_html = sent.get("formatted_html") or render_formatted_html(msg_text, None)
    tg_mid = int(sent["telegram_message_id"])
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, media_url,
            media_type, media_mime, media_filename, media_duration, media_meta_json,
            scheduled_at, transcript_text, transcript_status, transcript_engine,
            formatted_html, sent_at, reply_to_telegram_message_id,
            created_at, updated_at
        ) VALUES (?, ?, 'out', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dialog_id, telegram_message_id) DO UPDATE SET
            direction = 'out',
            text = excluded.text,
            media_url = COALESCE(excluded.media_url, messages.media_url),
            media_type = COALESCE(excluded.media_type, messages.media_type),
            media_mime = COALESCE(excluded.media_mime, messages.media_mime),
            media_filename = COALESCE(excluded.media_filename, messages.media_filename),
            media_duration = COALESCE(excluded.media_duration, messages.media_duration),
            media_meta_json = COALESCE(excluded.media_meta_json, messages.media_meta_json),
            scheduled_at = COALESCE(excluded.scheduled_at, messages.scheduled_at),
            transcript_text = COALESCE(excluded.transcript_text, messages.transcript_text),
            transcript_status = COALESCE(excluded.transcript_status, messages.transcript_status),
            transcript_engine = COALESCE(excluded.transcript_engine, messages.transcript_engine),
            formatted_html = excluded.formatted_html,
            sent_at = excluded.sent_at,
            reply_to_telegram_message_id = COALESCE(excluded.reply_to_telegram_message_id, messages.reply_to_telegram_message_id),
            updated_at = excluded.updated_at
        """,
        (
            int(dialog_id),
            tg_mid,
            msg_text,
            media_url,
            clean_mtype,
            clean_mime or None,
            safe_orig_name,
            clean_duration,
            media_meta_json,
            scheduled_at,
            transcript_text,
            transcript_status,
            transcript_engine,
            formatted_html,
            sent_at,
            int(reply_to) if reply_to else None,
            now,
            now,
        ),
    )
    preview = _media_preview_label(clean_mtype, msg_text, safe_orig_name)
    _mark_dialog_replied_out(conn, int(dialog_id), sent_at, preview, now)
    conn.commit()
    row = conn.execute(
        "SELECT * FROM messages WHERE dialog_id = ? AND telegram_message_id = ?",
        (int(dialog_id), tg_mid),
    ).fetchone()
    return _public_message(row)


async def start_direct_dialog(
    conn,
    handle: str,
    account_id: int | None = None,
    name: str | None = None,
    gateway=None,
) -> dict:
    raw = (handle or "").strip()
    if not raw:
        raise ValueError("Введите @username или номер телефона")
    clean_raw = re.sub(r"^https?://(?:www\.)?(?:t\.me|telegram\.me)/", "@", raw, flags=re.IGNORECASE).strip()

    target_acc = None
    if account_id is not None and int(account_id) > 0:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(account_id),)).fetchone()
        if row is not None:
            target_acc = as_dict(row)
            if str(target_acc.get("health") or "active").strip().lower() in (
                "unauthorized",
                "banned",
            ):
                raise ValueError("Аккаунт деавторизован, переподключите сессию")
    if target_acc is None:
        row = conn.execute(
            """
            SELECT * FROM accounts
            WHERE status = 'connected'
              AND COALESCE(health, 'active') NOT IN ('unauthorized', 'banned')
            ORDER BY id LIMIT 1
            """
        ).fetchone()
        if row is not None:
            target_acc = as_dict(row)
    if target_acc is None:
        row = conn.execute(
            """
            SELECT * FROM accounts
            WHERE COALESCE(health, 'active') NOT IN ('unauthorized', 'banned')
            ORDER BY id LIMIT 1
            """
        ).fetchone()
        if row is not None:
            target_acc = as_dict(row)
    if target_acc is None:
        raise ValueError("Подключите хотя бы один аккаунт Telegram или WhatsApp")

    acc_id = int(target_acc["id"])
    provider = str(target_acc.get("provider") or "telegram").strip().lower()
    if provider not in ("telegram", "whatsapp"):
        provider = "telegram"

    phone = None
    username = None
    resolved_tg_id = None
    resolved_name = (name or "").strip() or None

    digits = re.sub(r"\D", "", clean_raw)
    if clean_raw.startswith("+") or (digits and len(digits) >= 7 and not re.search(r"[A-Za-zА-Яа-я]", clean_raw)):
        phone = f"+{digits}"
    else:
        username = clean_raw.lstrip("@").split("/")[0].split("?")[0].strip() or None

    session_path = str(target_acc.get("session_path") or "")
    if (
        gateway is not None
        and target_acc.get("status") == "connected"
        and not session_path.startswith("data/sessions/demo")
        and hasattr(gateway, "search_dialogs")
    ):
        search_q = f"@{username}" if username else (phone or clean_raw)
        try:
            found = await gateway.search_dialogs(session_path, search_q, limit=1)
            if isinstance(found, list) and found:
                first = found[0]
                if first.get("telegram_user_id"):
                    resolved_tg_id = int(first["telegram_user_id"])
                if first.get("username"):
                    username = str(first["username"]).strip().lstrip("@")
                if first.get("name") and not resolved_name:
                    resolved_name = str(first["name"]).strip()
        except Exception:
            pass

    now = utc_now()
    lead_row = None
    if resolved_tg_id is not None:
        lead_row = conn.execute(
            "SELECT * FROM leads WHERE telegram_user_id = ? ORDER BY id LIMIT 1",
            (resolved_tg_id,),
        ).fetchone()
    if lead_row is None and username:
        lead_row = conn.execute(
            "SELECT * FROM leads WHERE lower(username) = lower(?) ORDER BY id LIMIT 1",
            (username,),
        ).fetchone()
    if lead_row is None and phone:
        phone_peer_id = int(digits[-15:]) if (digits and len(digits) >= 7) else None
        lead_row = conn.execute(
            """
            SELECT * FROM leads
            WHERE phone = ?
               OR phone = ?
               OR (? IS NOT NULL AND telegram_user_id = ?)
            ORDER BY id LIMIT 1
            """,
            (phone, digits[-15:], phone_peer_id, phone_peer_id),
        ).fetchone()
        if lead_row is None and digits:
            for cand in conn.execute(
                "SELECT * FROM leads WHERE phone IS NOT NULL AND phone != '' ORDER BY id"
            ).fetchall():
                if re.sub(r"\D", "", str(cand["phone"] or "")) == digits:
                    lead_row = cand
                    break

    display_name = resolved_name or (f"@{username}" if username else phone) or clean_raw
    if lead_row is not None:
        lead_id = int(lead_row["id"])
        if resolved_tg_id is not None and not lead_row["telegram_user_id"]:
            try:
                conn.execute(
                    "UPDATE leads SET telegram_user_id = ?, updated_at = ? WHERE id = ?",
                    (resolved_tg_id, now, lead_id),
                )
            except sqlite3.IntegrityError:
                pass
        conn.commit()
        dialog = open_dialog_by_lead(conn, lead_id, acc_id)
        updated_lead = as_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
    else:
        dialog = open_dialog_by_lead(
            conn,
            None,
            acc_id,
            telegram_user_id=resolved_tg_id,
            username=username,
            phone=phone,
            name=display_name,
        )
        updated_lead = {
            "id": None,
            "account_id": acc_id,
            "telegram_user_id": dialog.get("telegram_user_id"),
            "username": username,
            "name": display_name,
            "phone": phone,
            "status": "talking",
            "provider": provider,
            "dialog_id": dialog.get("id"),
        }
    return {"dialog": dialog, "lead": updated_lead}


_AVATAR_GRADIENTS = (
    ("#312E81", "#4F46E5", "#A5B4FC"),
    ("#064E3B", "#059669", "#A7F3D0"),
    ("#1E3A8A", "#2563EB", "#93C5FD"),
    ("#7C2D12", "#EA580C", "#FDBA74"),
    ("#701A75", "#C026D3", "#F5D0FE"),
    ("#0F172A", "#334155", "#E2E8F0"),
    ("#14532D", "#16A34A", "#BBF7D0"),
    ("#4C1D95", "#7C3AED", "#DDD6FE"),
)


def _build_dialog_avatar_svg(
    dialog_id: int,
    title: str = "",
    username: str = "",
    company: str = "",
    provider: str = "telegram",
) -> bytes:
    raw_title = (title or username or f"#{dialog_id}").strip()
    person_part = raw_title
    if "·" in raw_title:
        person_part = raw_title.split("·", 1)[0].strip() or raw_title
    _ = (company, provider)

    words = [w for w in re.split(r"[\s@._-]+", person_part) if w and any(ch.isalnum() for ch in w)]
    if len(words) >= 2:
        initials = (words[0][0] + words[1][0]).upper()
    elif len(words) == 1:
        initials = words[0][:2].upper()
    else:
        initials = "КЛ"

    seed_str = f"{raw_title.lower()}|{username.lower()}|{dialog_id}"
    idx = int(hashlib.sha256(seed_str.encode("utf-8")).hexdigest()[:8], 16) % len(_AVATAR_GRADIENTS)
    c_start, c_end, c_accent = _AVATAR_GRADIENTS[idx]

    safe_initials = html.escape(initials)

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80" viewBox="0 0 80 80" role="img" aria-label="{safe_initials}">
  <defs>
    <linearGradient id="g{dialog_id}" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="{c_start}"/>
      <stop offset="100%" stop-color="{c_end}"/>
    </linearGradient>
  </defs>
  <rect width="80" height="80" rx="22" fill="url(#g{dialog_id})"/>
  <circle cx="64" cy="16" r="24" fill="{c_accent}" fill-opacity="0.14"/>
  <rect x="2" y="2" width="76" height="76" rx="20" fill="none" stroke="#FFFFFF" stroke-opacity="0.16" stroke-width="1.5"/>
  <text x="40" y="50" text-anchor="middle" fill="#FFFFFF" font-family="Inter, -apple-system, BlinkMacSystemFont, sans-serif" font-size="30" font-weight="700" letter-spacing="0.4">{safe_initials}</text>
</svg>"""
    return svg.encode("utf-8")


_AVATAR_MISS_TTL_SECONDS = 86400.0
_AVATAR_ERROR_COOLDOWN_SECONDS = float(
    os.getenv("CRM_AVATAR_ERROR_COOLDOWN", "60.0") or "60.0"
)
_AVATAR_MAX_CONCURRENT = max(
    1, int(os.getenv("CRM_AVATAR_MAX_CONCURRENT", "3") or "3")
)
_AVATAR_ACQUIRE_TIMEOUT = float(
    os.getenv("CRM_AVATAR_ACQUIRE_TIMEOUT", "0.25") or "0.25"
)
_AVATAR_DOWNLOAD_TIMEOUT = float(
    os.getenv("CRM_AVATAR_TIMEOUT", "4.5") or "4.5"
)
_AVATAR_WARM_QUEUE_MAX = 150
_AVATAR_LOOP_SEMAPHORES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_AVATAR_LOOP_PENDING: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_AVATAR_LOOP_INFLIGHT: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_AVATAR_LOOP_WARM_QUEUES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_AVATAR_LOOP_WARM_SEEN: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_AVATAR_LOOP_WARM_TASKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_AVATAR_ERROR_COOLDOWN_UNTIL: dict[tuple[str, int], float] = {}

_PUBLIC_AVATAR_MAX_CONCURRENT = 6
_PUBLIC_AVATAR_ACQUIRE_TIMEOUT = 1.5
_PUBLIC_AVATAR_DOWNLOAD_TIMEOUT = 4.5
_PUBLIC_AVATAR_LIVE_MAX_CONCURRENT = 2
_PUBLIC_AVATAR_LIVE_ACQUIRE_TIMEOUT = 0.05
_PUBLIC_AVATAR_LIVE_DOWNLOAD_TIMEOUT = 2.0
_PUBLIC_AVATAR_MISS_TTL_SECONDS = 600.0
_PUBLIC_AVATAR_MAX_BYTES = 2 * 1024 * 1024
_PUBLIC_AVATAR_LOOP_SEMAPHORES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_PUBLIC_AVATAR_LOOP_PENDING: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_PUBLIC_AVATAR_LIVE_SEMAPHORES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_PUBLIC_AVATAR_LIVE_PENDING: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_PUBLIC_AVATAR_LOOP_INFLIGHT: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_PUBLIC_AVATAR_MISS_UNTIL: dict[tuple[str, int], float] = {}
_TME_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_TME_IMG_CLASS_RE = re.compile(r"""class\s*=\s*["'][^"']*\btgme_page_photo_image\b[^"']*["']""", re.IGNORECASE)
_TME_IMG_SRC_RE = re.compile(r"""src\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_TME_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,64}$")


def is_public_avatar_fetch_enabled() -> bool:
    """Return True when public t.me/<username> avatar fallback/warmer may run."""
    raw = os.environ.get("CRMTG_PUBLIC_AVATAR_FETCH", "1").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return httpx is not None


def _extract_tme_photo_url(html_text: str) -> str | None:
    """Extract and validate real Telegram profile photo URL from a t.me HTML page."""
    if not html_text:
        return None
    for tag_match in _TME_IMG_TAG_RE.finditer(html_text):
        tag = tag_match.group(0)
        if not _TME_IMG_CLASS_RE.search(tag):
            continue
        src_match = _TME_IMG_SRC_RE.search(tag)
        if not src_match:
            continue
        candidate = html.unescape(src_match.group(1)).strip()
        if not candidate:
            continue
        parsed = urlparse(candidate)
        if parsed.scheme != "https":
            continue
        host = (parsed.hostname or "").lower().rstrip(".")
        allowed = (
            host == "telesco.pe"
            or host.endswith(".telesco.pe")
            or host == "cdn-telegram.org"
            or host.endswith(".cdn-telegram.org")
            or (host.endswith(".telegram.org") and host != "telegram.org")
        )
        if not allowed or "t_logo" in (parsed.path or "").lower():
            continue
        return candidate
    return None


def _sniff_avatar_mime(data: bytes | None) -> str | None:
    """Identify JPEG/PNG/WebP image MIME from magic bytes (>64B)."""
    if not data or len(data) <= 64:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _set_public_avatar_miss(cd_key: tuple[str, int], seconds: float) -> None:
    now = time.monotonic()
    if len(_PUBLIC_AVATAR_MISS_UNTIL) > 4096:
        expired = [k for k, exp in _PUBLIC_AVATAR_MISS_UNTIL.items() if exp <= now]
        for k in expired:
            _PUBLIC_AVATAR_MISS_UNTIL.pop(k, None)
        if len(_PUBLIC_AVATAR_MISS_UNTIL) > 4096:
            _PUBLIC_AVATAR_MISS_UNTIL.clear()
    _PUBLIC_AVATAR_MISS_UNTIL[cd_key] = now + max(1.0, float(seconds))


def _scan_avatar_cache_sets() -> tuple[frozenset[int], frozenset[int]]:
    """Return (cached_jpg_dialog_ids, fresh_none_dialog_ids) from the disk cache with 15s + dir mtime cache."""
    avatars_dir = INBOX_MEDIA_DIR / "avatars"
    try:
        dir_st = avatars_dir.stat()
    except OSError:
        empty: frozenset[int] = frozenset()
        return empty, empty
    dir_mtime_ns = int(getattr(dir_st, "st_mtime_ns", 0))
    cache_key = str(INBOX_MEDIA_DIR)
    now_m = time.monotonic()
    with _AVATAR_SCAN_LOCK:
        hit = _AVATAR_SCAN_CACHE.get(cache_key)
        if (
            hit is not None
            and hit[1] == dir_mtime_ns
            and (now_m - hit[0]) < _AVATAR_SCAN_TTL_SECONDS
        ):
            return hit[2], hit[3]

    cached_jpg_ids: set[int] = set()
    fresh_none_ids: set[int] = set()
    now_ts = time.time()
    try:
        with os.scandir(avatars_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.startswith("dialog_"):
                    continue
                if name.endswith(".jpg"):
                    did = safe_int(name[7:-4])
                    if did is None:
                        continue
                    try:
                        if entry.is_file() and entry.stat().st_size > 64:
                            cached_jpg_ids.add(did)
                    except OSError as exc:
                        logger.debug("avatar jpg stat skipped %s: %s", name, exc)
                elif name.endswith(".none"):
                    did = safe_int(name[7:-5])
                    if did is None:
                        continue
                    try:
                        if entry.is_file() and (now_ts - entry.stat().st_mtime) < _AVATAR_MISS_TTL_SECONDS:
                            fresh_none_ids.add(did)
                    except OSError as exc:
                        logger.debug("avatar miss stat skipped %s: %s", name, exc)
    except OSError:
        return frozenset(cached_jpg_ids), frozenset(fresh_none_ids)

    frozen_jpg = frozenset(cached_jpg_ids)
    frozen_none = frozenset(fresh_none_ids)
    with _AVATAR_SCAN_LOCK:
        if len(_AVATAR_SCAN_CACHE) > 8:
            _AVATAR_SCAN_CACHE.clear()
        _AVATAR_SCAN_CACHE[cache_key] = (
            time.monotonic(),
            dir_mtime_ns,
            frozen_jpg,
            frozen_none,
        )
    return frozen_jpg, frozen_none


def _attach_avatar_cache_flags(rows: list[dict]) -> None:
    if not rows:
        return
    cached_jpg_ids, fresh_none_ids = _scan_avatar_cache_sets()
    for row in rows:
        did = safe_int(row.get("id") if row.get("id") is not None else row.get("dialog_id"))
        row["avatar_cached"] = bool(did is not None and did in cached_jpg_ids)
        row["avatar_missing"] = bool(did is not None and did in fresh_none_ids)


def _avatar_cache_scope(conn, gateway) -> str:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        db_file = str(row[2] or "") if row else ""
    except Exception:
        db_file = ""
    if not db_file or db_file == ":memory:":
        db_file = f"mem:{id(conn)}"
    return f"{INBOX_MEDIA_DIR}|{db_file}|{id(gateway)}"


def _set_avatar_error_cooldown(cd_key: tuple[str, int], seconds: float) -> None:
    now = time.monotonic()
    if len(_AVATAR_ERROR_COOLDOWN_UNTIL) > 4096:
        expired = [k for k, exp in _AVATAR_ERROR_COOLDOWN_UNTIL.items() if exp <= now]
        for k in expired:
            _AVATAR_ERROR_COOLDOWN_UNTIL.pop(k, None)
        if len(_AVATAR_ERROR_COOLDOWN_UNTIL) > 4096:
            _AVATAR_ERROR_COOLDOWN_UNTIL.clear()
    _AVATAR_ERROR_COOLDOWN_UNTIL[cd_key] = now + max(1.0, float(seconds))


def _is_fresh_miss_marker(miss_marker: Path) -> bool:
    if not miss_marker.exists():
        return False
    try:
        age = time.time() - miss_marker.stat().st_mtime
        return age < _AVATAR_MISS_TTL_SECONDS
    except Exception:
        return True


async def _drain_avatar_warm_queue(loop: asyncio.AbstractEventLoop) -> None:
    queue = _AVATAR_LOOP_WARM_QUEUES.get(loop)
    seen = _AVATAR_LOOP_WARM_SEEN.get(loop)
    try:
        while queue:
            conn_ref, did, gw_ref, cd_key = queue.popleft()
            if seen is not None:
                seen.discard(cd_key)
            await asyncio.sleep(0.08)
            try:
                await get_dialog_avatar_with_cache(
                    conn_ref, did, gateway=gw_ref, _allow_bg_warm=False
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("avatar warm queue item skipped dialog_id=%s: %s", did, exc)
    except asyncio.CancelledError:
        return
    finally:
        cur = _AVATAR_LOOP_WARM_TASKS.get(loop)
        if cur is asyncio.current_task():
            _AVATAR_LOOP_WARM_TASKS.pop(loop, None)


async def stop_avatar_warm_tasks() -> None:
    """Cancel queued/running per-loop avatar warmer tasks before gateway teardown."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    queue = _AVATAR_LOOP_WARM_QUEUES.get(loop)
    if queue is not None:
        queue.clear()
    seen = _AVATAR_LOOP_WARM_SEEN.get(loop)
    if seen is not None:
        seen.clear()
    task = _AVATAR_LOOP_WARM_TASKS.pop(loop, None)
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            logger.debug("avatar warm queue task cancelled cleanly")
        except Exception as exc:
            logger.debug("avatar warm queue task shutdown error: %s", exc)


def _enqueue_avatar_warm(conn, dialog_id: int | None, gateway, cd_key: tuple[str, int]) -> None:
    if conn is None or dialog_id is None:
        return
    if gateway is None and not is_public_avatar_fetch_enabled():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    queue = _AVATAR_LOOP_WARM_QUEUES.get(loop)
    if queue is None:
        queue = deque()
        _AVATAR_LOOP_WARM_QUEUES[loop] = queue
    seen = _AVATAR_LOOP_WARM_SEEN.get(loop)
    if seen is None:
        seen = set()
        _AVATAR_LOOP_WARM_SEEN[loop] = seen
    if cd_key in seen or len(queue) >= _AVATAR_WARM_QUEUE_MAX:
        return
    seen.add(cd_key)
    queue.append((conn, int(dialog_id), gateway, cd_key))
    task = _AVATAR_LOOP_WARM_TASKS.get(loop)
    if task is None or task.done():
        _AVATAR_LOOP_WARM_TASKS[loop] = loop.create_task(_drain_avatar_warm_queue(loop))


async def warm_recent_dialog_avatars(
    conn,
    gateway=None,
    limit: int = 120,
    delay_sec: float = 0.08,
) -> int:
    """Warm real Telegram profile photos sequentially for recent uncached CRM dialogs."""
    has_gateway = gateway is not None and hasattr(gateway, "download_profile_photo")
    public_enabled = is_public_avatar_fetch_enabled()
    if conn is None or (not has_gateway and not public_enabled):
        return 0
    cap = max(1, int(limit or 120))
    cached_jpg_ids, fresh_none_ids = _scan_avatar_cache_sets()
    try:
        with locked_conn(conn):
            rows = conn.execute(
                """
                SELECT d.id, d.peer_id
                FROM dialogs d
                JOIN accounts a ON a.id = d.account_id
                WHERE lower(COALESCE(d.provider, a.provider, 'telegram')) = 'telegram'
                  AND COALESCE(a.session_path, '') != ''
                  AND COALESCE(a.session_path, '') NOT LIKE 'data/sessions/demo%'
                  AND d.peer_type = 'user'
                  AND COALESCE(d.is_group, 0) = 0
                  AND COALESCE(d.archived, 0) = 0
                  AND d.peer_id IS NOT NULL
                  AND (
                      (? = 1 AND a.status = 'connected' AND COALESCE(a.health, 'active') NOT IN ('unauthorized', 'banned'))
                      OR (? = 1 AND TRIM(COALESCE(d.username, '')) != '')
                  )
                ORDER BY (COALESCE(d.unread_count, 0) > 0) DESC,
                         COALESCE(d.last_message_at, '') DESC,
                         d.id DESC
                """,
                (1 if has_gateway else 0, 1 if public_enabled else 0),
            ).fetchall()
    except Exception as exc:
        logger.debug("warm_recent_dialog_avatars query failed: %s", exc)
        return 0

    targets: list[int] = []
    for row in rows:
        did = safe_int(row["id"])
        if did is None or _is_synthetic_peer_id(row["peer_id"]):
            continue
        if did in cached_jpg_ids or did in fresh_none_ids:
            continue
        targets.append(did)
        if len(targets) >= cap:
            break

    warmed = 0
    for idx, did in enumerate(targets):
        try:
            _bytes, mime, _cc = await get_dialog_avatar_with_cache(
                conn, did, gateway=gateway, _allow_bg_warm=False
            )
            if mime.startswith("image/") and mime != "image/svg+xml":
                warmed += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("warm_recent_dialog_avatars item failed dialog_id=%s: %s", did, exc)
        if delay_sec > 0 and idx + 1 < len(targets):
            await asyncio.sleep(delay_sec)
    return warmed


async def _fetch_dialog_avatar_from_public_tme(
    username: str | None,
    cached_jpg: Path,
    cd_key: tuple[str, int],
    *,
    conn=None,
    dialog_id: int | None = None,
    gateway=None,
    _allow_bg_warm: bool = True,
) -> tuple[bytes | None, bool]:
    """Fetch public Telegram avatar from https://t.me/<username> into cached_jpg."""
    if httpx is None:
        return (None, False)
    clean_un = clean_tg_username(username)
    if not clean_un or not _TME_USERNAME_RE.fullmatch(clean_un):
        return (None, False)
    now_mono = time.monotonic()
    if _PUBLIC_AVATAR_MISS_UNTIL.get(cd_key, 0.0) > now_mono:
        return (None, False)
    if _AVATAR_ERROR_COOLDOWN_UNTIL.get(cd_key, 0.0) > now_mono:
        return (None, True)

    loop = asyncio.get_running_loop()
    inflight_map = _PUBLIC_AVATAR_LOOP_INFLIGHT.get(loop)
    if inflight_map is None:
        inflight_map = {}
        _PUBLIC_AVATAR_LOOP_INFLIGHT[loop] = inflight_map

    existing_fut = inflight_map.get(cd_key)
    if existing_fut is not None:
        try:
            await asyncio.wait_for(
                asyncio.shield(existing_fut),
                timeout=_PUBLIC_AVATAR_DOWNLOAD_TIMEOUT + _PUBLIC_AVATAR_ACQUIRE_TIMEOUT,
            )
        except Exception as exc:
            logger.debug("public avatar inflight wait failed %s: %s", clean_un, exc)
        if cached_jpg.exists() and cached_jpg.is_file() and cached_jpg.stat().st_size > 64:
            raw = cached_jpg.read_bytes()
            if _sniff_avatar_mime(raw):
                return (raw, False)
        if _PUBLIC_AVATAR_MISS_UNTIL.get(cd_key, 0.0) > time.monotonic():
            return (None, False)
        return (None, True)

    sem_map = _PUBLIC_AVATAR_LIVE_SEMAPHORES if _allow_bg_warm else _PUBLIC_AVATAR_LOOP_SEMAPHORES
    pend_map = _PUBLIC_AVATAR_LIVE_PENDING if _allow_bg_warm else _PUBLIC_AVATAR_LOOP_PENDING
    sem_cap = _PUBLIC_AVATAR_LIVE_MAX_CONCURRENT if _allow_bg_warm else _PUBLIC_AVATAR_MAX_CONCURRENT
    acquire_timeout = (
        _PUBLIC_AVATAR_LIVE_ACQUIRE_TIMEOUT if _allow_bg_warm else _PUBLIC_AVATAR_ACQUIRE_TIMEOUT
    )
    download_timeout = (
        _PUBLIC_AVATAR_LIVE_DOWNLOAD_TIMEOUT if _allow_bg_warm else _PUBLIC_AVATAR_DOWNLOAD_TIMEOUT
    )
    connect_timeout = 1.0 if _allow_bg_warm else 2.5

    sem = sem_map.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(sem_cap)
        sem_map[loop] = sem

    pending_count = int(pend_map.get(loop, 0) or 0)
    max_pending = sem_cap if _allow_bg_warm else _PUBLIC_AVATAR_MAX_CONCURRENT * 2
    if pending_count >= max_pending:
        if _allow_bg_warm:
            _enqueue_avatar_warm(conn, dialog_id, gateway, cd_key)
        return (None, True)

    pend_map[loop] = pending_count + 1
    fut = loop.create_future()
    inflight_map[cd_key] = fut
    sem_acquired = False
    tmp_jpg = cached_jpg.parent / f".tmp_pub_{cached_jpg.stem}_{os.getpid()}_{time.monotonic_ns()}.jpg"
    try:
        try:
            await asyncio.wait_for(sem.acquire(), timeout=acquire_timeout)
            sem_acquired = True
        except asyncio.TimeoutError:
            if _allow_bg_warm:
                _enqueue_avatar_warm(conn, dialog_id, gateway, cd_key)
            return (None, True)

        if cached_jpg.exists() and cached_jpg.is_file() and cached_jpg.stat().st_size > 64:
            raw = cached_jpg.read_bytes()
            if _sniff_avatar_mime(raw):
                return (raw, False)

        verify_ctx = certifi.where() if certifi is not None else True
        timeout_cfg = httpx.Timeout(download_timeout, connect=connect_timeout)
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/125.0 Safari/537.36"
        }
        async with httpx.AsyncClient(
            verify=verify_ctx,
            follow_redirects=True,
            timeout=timeout_cfg,
            headers=headers,
        ) as client:
            page_resp = await client.get(f"https://t.me/{clean_un}")
            if page_resp.status_code == 404:
                _set_public_avatar_miss(cd_key, _PUBLIC_AVATAR_MISS_TTL_SECONDS)
                return (None, False)
            if page_resp.status_code != 200:
                _set_avatar_error_cooldown(cd_key, _AVATAR_ERROR_COOLDOWN_SECONDS)
                return (None, True)

            photo_url = _extract_tme_photo_url(page_resp.text)
            if not photo_url:
                _set_public_avatar_miss(cd_key, _PUBLIC_AVATAR_MISS_TTL_SECONDS)
                return (None, False)

            img_resp = await client.get(photo_url)
            if img_resp.status_code != 200:
                _set_avatar_error_cooldown(cd_key, _AVATAR_ERROR_COOLDOWN_SECONDS)
                return (None, True)

            img_bytes = img_resp.content
            if len(img_bytes) > _PUBLIC_AVATAR_MAX_BYTES or _sniff_avatar_mime(img_bytes) is None:
                _set_avatar_error_cooldown(cd_key, _AVATAR_ERROR_COOLDOWN_SECONDS)
                return (None, True)

            cached_jpg.parent.mkdir(parents=True, exist_ok=True)
            tmp_jpg.write_bytes(img_bytes)
            os.replace(tmp_jpg, cached_jpg)
            _AVATAR_ERROR_COOLDOWN_UNTIL.pop(cd_key, None)
            _PUBLIC_AVATAR_MISS_UNTIL.pop(cd_key, None)
            return (img_bytes, False)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("public t.me avatar fetch error username=%s: %s", clean_un, exc)
        _set_avatar_error_cooldown(cd_key, _AVATAR_ERROR_COOLDOWN_SECONDS)
        return (None, True)
    finally:
        try:
            tmp_jpg.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("public avatar tmp unlink skipped: %s", exc)
        if sem_acquired:
            sem.release()
        cur_pending = int(pend_map.get(loop, 0) or 0)
        pend_map[loop] = max(0, cur_pending - 1)
        inflight_map.pop(cd_key, None)
        if not fut.done():
            fut.set_result(None)


async def _fetch_dialog_avatar_from_gateway(
    gateway,
    session_path: str,
    peer_id: int | str,
    username: str | None,
    cached_jpg: Path,
    miss_marker: Path,
    cd_key: tuple[str, int],
    *,
    conn=None,
    dialog_id: int | None = None,
    _allow_bg_warm: bool = True,
) -> tuple[bytes | None, bool]:
    numeric_peer = safe_int(peer_id)
    tg_target: int | str = numeric_peer if numeric_peer is not None else str(peer_id or "").strip()
    if tg_target == "":
        return (None, False)

    if _AVATAR_ERROR_COOLDOWN_UNTIL.get(cd_key, 0.0) > time.monotonic():
        return (None, True)

    loop = asyncio.get_running_loop()
    inflight_map = _AVATAR_LOOP_INFLIGHT.get(loop)
    if inflight_map is None:
        inflight_map = {}
        _AVATAR_LOOP_INFLIGHT[loop] = inflight_map

    existing_fut = inflight_map.get(cd_key)
    if existing_fut is not None:
        try:
            await asyncio.wait_for(
                asyncio.shield(existing_fut),
                timeout=_AVATAR_ACQUIRE_TIMEOUT,
            )
        except Exception:
            pass
        if cached_jpg.exists() and cached_jpg.is_file() and cached_jpg.stat().st_size > 64:
            return (cached_jpg.read_bytes(), False)
        if _is_fresh_miss_marker(miss_marker):
            return (None, False)
        return (None, True)

    sem = _AVATAR_LOOP_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_AVATAR_MAX_CONCURRENT)
        _AVATAR_LOOP_SEMAPHORES[loop] = sem

    pending_count = int(_AVATAR_LOOP_PENDING.get(loop, 0) or 0)
    max_pending = _AVATAR_MAX_CONCURRENT + 2
    if pending_count >= max_pending:
        if _allow_bg_warm:
            _enqueue_avatar_warm(conn, dialog_id, gateway, cd_key)
        return (None, True)

    _AVATAR_LOOP_PENDING[loop] = pending_count + 1
    fut = loop.create_future()
    inflight_map[cd_key] = fut
    sem_acquired = False
    tmp_jpg = cached_jpg.parent / f".tmp_{cached_jpg.stem}_{os.getpid()}_{time.monotonic_ns()}.jpg"
    try:
        try:
            await asyncio.wait_for(sem.acquire(), timeout=_AVATAR_ACQUIRE_TIMEOUT)
            sem_acquired = True
        except asyncio.TimeoutError:
            if _allow_bg_warm:
                _enqueue_avatar_warm(conn, dialog_id, gateway, cd_key)
            return (None, True)

        if getattr(gateway, "_supports_avatar_username", False):
            dl_coro = gateway.download_profile_photo(
                session_path,
                tg_target,
                str(tmp_jpg),
                username=username,
            )
        else:
            dl_coro = gateway.download_profile_photo(
                session_path, tg_target, str(tmp_jpg)
            )
        saved = await asyncio.wait_for(dl_coro, timeout=_AVATAR_DOWNLOAD_TIMEOUT)
        saved_path = Path(str(saved)) if saved else None
        if saved_path and saved_path.exists() and saved_path.is_file() and saved_path.stat().st_size > 64:
            if saved_path.resolve() == tmp_jpg.resolve():
                jpg_bytes = tmp_jpg.read_bytes()
                os.replace(tmp_jpg, cached_jpg)
            else:
                jpg_bytes = saved_path.read_bytes()
                tmp_jpg.write_bytes(jpg_bytes)
                os.replace(tmp_jpg, cached_jpg)
            _AVATAR_ERROR_COOLDOWN_UNTIL.pop(cd_key, None)
            _invalidate_avatar_cache_sets()
            return (jpg_bytes, False)

        outcome = (
            gateway.get_avatar_outcome(session_path, tg_target)
            if callable(getattr(gateway, "get_avatar_outcome", None))
            else None
        )
        if outcome == "busy":
            if _allow_bg_warm:
                _enqueue_avatar_warm(conn, dialog_id, gateway, cd_key)
            return (None, True)
        if outcome == "transient" or (
            callable(getattr(gateway, "was_avatar_transient_miss", None))
            and gateway.was_avatar_transient_miss(session_path, tg_target)
        ):
            _set_avatar_error_cooldown(cd_key, _AVATAR_ERROR_COOLDOWN_SECONDS)
            return (None, True)
        try:
            miss_marker.write_bytes(b"0")
            _invalidate_avatar_cache_sets()
        except Exception:
            pass
        return (None, False)
    except asyncio.CancelledError:
        raise
    except Exception:
        _set_avatar_error_cooldown(cd_key, _AVATAR_ERROR_COOLDOWN_SECONDS)
        return (None, True)
    finally:
        try:
            tmp_jpg.unlink(missing_ok=True)
        except Exception:
            pass
        if sem_acquired:
            sem.release()
        cur_pending = int(_AVATAR_LOOP_PENDING.get(loop, 0) or 0)
        _AVATAR_LOOP_PENDING[loop] = max(0, cur_pending - 1)
        inflight_map.pop(cd_key, None)
        if not fut.done():
            fut.set_result(None)


async def get_dialog_avatar_with_cache(
    conn,
    dialog_id: int,
    gateway=None,
    *,
    _allow_bg_warm: bool = True,
) -> tuple[bytes, str, str]:
    row = conn.execute(
        """
        SELECT d.*,
               a.session_path, a.status AS account_status, a.provider AS account_provider,
               a.health AS account_health,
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
    data = as_dict(row)

    avatars_dir = INBOX_MEDIA_DIR / "avatars"
    avatars_dir.mkdir(parents=True, exist_ok=True)
    cached_jpg = avatars_dir / f"dialog_{int(dialog_id)}.jpg"
    if cached_jpg.exists() and cached_jpg.is_file() and cached_jpg.stat().st_size > 64:
        cached_bytes = cached_jpg.read_bytes()
        return (
            cached_bytes,
            _sniff_avatar_mime(cached_bytes) or "image/jpeg",
            "private, max-age=3600",
        )

    session_path = str(data.get("session_path") or "").strip()
    provider = str(data.get("provider") or data.get("account_provider") or "telegram").strip().lower()
    account_health = str(data.get("account_health") or "active").strip().lower()
    peer_id = data.get("peer_id")
    miss_marker = avatars_dir / f"dialog_{int(dialog_id)}.none"
    cd_key = (_avatar_cache_scope(conn, gateway), int(dialog_id))

    can_fetch_tg = (
        gateway is not None
        and hasattr(gateway, "download_profile_photo")
        and data.get("account_status") == "connected"
        and account_health not in ("unauthorized", "banned")
        and provider == "telegram"
        and session_path
        and not session_path.startswith("data/sessions/demo")
        and peer_id is not None
        and not _is_synthetic_peer_id(peer_id)
        and not _is_fresh_miss_marker(miss_marker)
    )
    is_transient = False
    if can_fetch_tg:
        jpg_bytes, is_transient = await _fetch_dialog_avatar_from_gateway(
            gateway=gateway,
            session_path=session_path,
            peer_id=peer_id,
            username=data.get("username"),
            cached_jpg=cached_jpg,
            miss_marker=miss_marker,
            cd_key=cd_key,
            conn=conn,
            dialog_id=int(dialog_id),
            _allow_bg_warm=_allow_bg_warm,
        )
        if jpg_bytes:
            return (
                jpg_bytes,
                _sniff_avatar_mime(jpg_bytes) or "image/jpeg",
                "private, max-age=3600",
            )

    can_fetch_public = (
        is_public_avatar_fetch_enabled()
        and provider == "telegram"
        and not session_path.startswith("data/sessions/demo")
        and not _is_synthetic_peer_id(peer_id)
        and not _is_fresh_miss_marker(miss_marker)
        and bool(str(data.get("username") or "").strip())
    )
    if can_fetch_public:
        pub_bytes, pub_transient = await _fetch_dialog_avatar_from_public_tme(
            username=data.get("username"),
            cached_jpg=cached_jpg,
            cd_key=cd_key,
            conn=conn,
            dialog_id=int(dialog_id),
            gateway=gateway,
            _allow_bg_warm=_allow_bg_warm,
        )
        if pub_bytes:
            return (
                pub_bytes,
                _sniff_avatar_mime(pub_bytes) or "image/jpeg",
                "private, max-age=3600",
            )
        is_transient = bool(is_transient or pub_transient)

    svg_bytes = _build_dialog_avatar_svg(
        dialog_id=int(dialog_id),
        title=str(data.get("title") or data.get("lead_name") or ""),
        username=str(data.get("username") or ""),
        company=str(data.get("lead_company") or ""),
        provider=provider,
    )
    cache_control = "private, no-store" if is_transient else "private, max-age=300"
    return (svg_bytes, "image/svg+xml", cache_control)


async def get_dialog_avatar(
    conn,
    dialog_id: int,
    gateway=None,
) -> tuple[bytes, str]:
    data, mime, _cache_control = await get_dialog_avatar_with_cache(
        conn, dialog_id, gateway=gateway
    )
    return (data, mime)


def _resolve_dialog_and_peer(conn, dialog_id: int, *, require_connected: bool = False) -> tuple[dict, dict, int | str]:
    dialog_row = conn.execute("SELECT * FROM dialogs WHERE id = ?", (int(dialog_id),)).fetchone()
    if dialog_row is None:
        raise LookupError("dialog")
    dialog = as_dict(dialog_row)
    account_row = conn.execute(
        "SELECT * FROM accounts WHERE id = ?", (dialog["account_id"],)
    ).fetchone()
    if account_row is None:
        raise LookupError("account")
    account = as_dict(account_row)
    if require_connected and account.get("status") != "connected":
        raise ValueError("Аккаунт не подключён")
    peer_target: int | str = int(dialog["peer_id"])
    if _is_synthetic_peer_id(peer_target) and dialog.get("username"):
        peer_target = f"@{str(dialog['username']).strip().lstrip('@')}"
    return dialog, account, peer_target


async def react_dialog_message(
    conn,
    dialog_id: int,
    msg_id: int,
    emoji: str | None,
    *,
    gateway=None,
    actor: str = "Владислав",
) -> dict:
    _ensure_v7_message_columns(conn)
    dialog, account, peer_target = _resolve_dialog_and_peer(
        conn, dialog_id, require_connected=(gateway is not None)
    )
    res = toggle_message_reaction(conn, dialog_id, msg_id, emoji, actor=actor)
    clean_emoji = res.get("emoji")
    me_active = bool(
        clean_emoji
        and any(
            r.get("emoji") == clean_emoji and r.get("me")
            for r in (res.get("reactions") or [])
        )
    )
    tg_emoji = clean_emoji if me_active else None
    tg_mid = res.get("telegram_message_id")
    if gateway is not None and hasattr(gateway, "send_reaction") and tg_mid is not None:
        try:
            await gateway.send_reaction(
                account["session_path"], peer_target, int(tg_mid), tg_emoji
            )
        except Exception as exc:
            uname = str(dialog.get("username") or "").strip().lstrip("@")
            if uname and peer_target != f"@{uname}" and "could not find the input entity" in str(exc).casefold():
                await gateway.send_reaction(
                    account["session_path"], f"@{uname}", int(tg_mid), tg_emoji
                )
            else:
                raise
    return {"ok": True, **res}


async def forward_dialog_message(
    conn,
    dialog_id: int,
    msg_id: int,
    target_dialog_id: int,
    *,
    gateway=None,
) -> dict:
    _ensure_v7_message_columns(conn)
    src_dialog, account, from_peer = _resolve_dialog_and_peer(
        conn, dialog_id, require_connected=(gateway is not None)
    )
    src_row = _find_dialog_message(conn, dialog_id, msg_id)
    src_msg = as_dict(src_row)
    dst_dialog, _, to_peer = _resolve_dialog_and_peer(conn, target_dialog_id)

    src_tg_mid = int(src_msg.get("telegram_message_id") or src_msg["id"])
    fwd_res: dict = {}
    if gateway is not None and hasattr(gateway, "forward_message"):
        try:
            fwd_res = await gateway.forward_message(
                account["session_path"], from_peer, src_tg_mid, to_peer
            )
        except Exception as exc:
            uname = str(dst_dialog.get("username") or "").strip().lstrip("@")
            if uname and to_peer != f"@{uname}" and "could not find the input entity" in str(exc).casefold():
                fwd_res = await gateway.forward_message(
                    account["session_path"], from_peer, src_tg_mid, f"@{uname}"
                )
            else:
                raise
    else:
        next_row = conn.execute(
            "SELECT COALESCE(MAX(telegram_message_id), 9000) + 1 AS next_id FROM messages WHERE dialog_id = ?",
            (int(target_dialog_id),),
        ).fetchone()
        fwd_res = {
            "telegram_message_id": int(next_row["next_id"]),
            "sent_at": utc_now(),
        }

    new_tg_mid = fwd_res.get("telegram_message_id")
    if new_tg_mid is None:
        next_row = conn.execute(
            "SELECT COALESCE(MAX(telegram_message_id), 9000) + 1 AS next_id FROM messages WHERE dialog_id = ?",
            (int(target_dialog_id),),
        ).fetchone()
        new_tg_mid = int(next_row["next_id"])
    new_tg_mid = int(new_tg_mid)

    now = utc_now()
    sent_at = str(fwd_res.get("sent_at") or now)
    msg_text = str(fwd_res.get("text") or src_msg.get("text") or "")
    formatted_html = src_msg.get("formatted_html") or render_formatted_html(msg_text, src_msg.get("entities_json"))
    source_label = (
        src_dialog.get("title")
        or (f"@{src_dialog['username']}" if src_dialog.get("username") else None)
        or str(src_dialog.get("peer_id") or dialog_id)
    )
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, media_url,
            media_type, media_mime, media_filename, media_duration, media_meta_json,
            forwarded_from, entities_json, formatted_html, sent_at, created_at, updated_at
        ) VALUES (?, ?, 'out', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dialog_id, telegram_message_id) DO UPDATE SET
            direction = 'out',
            text = excluded.text,
            forwarded_from = COALESCE(excluded.forwarded_from, messages.forwarded_from),
            formatted_html = excluded.formatted_html,
            sent_at = excluded.sent_at,
            updated_at = excluded.updated_at
        """,
        (
            int(target_dialog_id),
            new_tg_mid,
            msg_text,
            src_msg.get("media_url"),
            src_msg.get("media_type"),
            src_msg.get("media_mime"),
            src_msg.get("media_filename"),
            src_msg.get("media_duration"),
            src_msg.get("media_meta_json"),
            str(source_label),
            src_msg.get("entities_json"),
            formatted_html,
            sent_at,
            now,
            now,
        ),
    )
    preview = _media_preview_label(src_msg.get("media_type"), msg_text, src_msg.get("media_filename"))
    _mark_dialog_replied_out(conn, int(target_dialog_id), sent_at, preview, now)
    conn.commit()
    created_row = conn.execute(
        "SELECT * FROM messages WHERE dialog_id = ? AND telegram_message_id = ?",
        (int(target_dialog_id), new_tg_mid),
    ).fetchone()
    return {"ok": True, **_public_message(created_row)}


async def delete_dialog_message_action(
    conn,
    dialog_id: int,
    msg_id: int,
    *,
    revoke: bool = True,
    gateway=None,
    actor: str = "Влад",
) -> dict:
    _ensure_v7_message_columns(conn)
    dialog, account, peer_target = _resolve_dialog_and_peer(
        conn, dialog_id, require_connected=(gateway is not None)
    )
    res = soft_delete_message(conn, dialog_id, msg_id, deleted_by=actor)
    tg_mid = res.get("telegram_message_id")
    if gateway is not None and hasattr(gateway, "delete_message") and tg_mid is not None:
        try:
            await gateway.delete_message(
                account["session_path"], peer_target, int(tg_mid), revoke=bool(revoke)
            )
        except Exception as exc:
            uname = str(dialog.get("username") or "").strip().lstrip("@")
            if uname and peer_target != f"@{uname}" and "could not find the input entity" in str(exc).casefold():
                await gateway.delete_message(
                    account["session_path"], f"@{uname}", int(tg_mid), revoke=bool(revoke)
                )
            else:
                raise
    return {"ok": True, "revoke": bool(revoke), **res}


async def pin_dialog_message_action(
    conn,
    dialog_id: int,
    msg_id: int,
    *,
    unpin: bool = False,
    gateway=None,
) -> dict:
    _ensure_v7_message_columns(conn)
    dialog, account, peer_target = _resolve_dialog_and_peer(
        conn, dialog_id, require_connected=(gateway is not None)
    )
    res = set_message_pinned(conn, dialog_id, msg_id, pinned=not unpin, unpin=unpin)
    tg_mid = res.get("telegram_message_id")
    if gateway is not None and hasattr(gateway, "pin_message") and tg_mid is not None:
        try:
            await gateway.pin_message(
                account["session_path"], peer_target, int(tg_mid), unpin=bool(unpin)
            )
        except Exception as exc:
            uname = str(dialog.get("username") or "").strip().lstrip("@")
            if uname and peer_target != f"@{uname}" and "could not find the input entity" in str(exc).casefold():
                await gateway.pin_message(
                    account["session_path"], f"@{uname}", int(tg_mid), unpin=bool(unpin)
                )
            else:
                raise
    return {"ok": True, **res}


async def transcribe_dialog_message_action(
    conn,
    dialog_id: int,
    msg_id: int,
    *,
    gateway=None,
) -> dict:
    _ensure_v7_message_columns(conn)
    dialog, account, peer_target = _resolve_dialog_and_peer(conn, dialog_id)
    msg_row = _find_dialog_message(conn, dialog_id, msg_id)
    msg = as_dict(msg_row)
    tg_mid = msg.get("telegram_message_id") or msg["id"]
    mtype = str(msg.get("media_type") or "voice").strip().lower()
    media_url = str(msg.get("media_url") or "").strip()

    local_path: Path | None = None
    if media_url.startswith("/media/inbox/"):
        cand = INBOX_MEDIA_DIR / Path(media_url).name
        if cand.is_file() and cand.stat().st_size > 0:
            local_path = cand

    if local_path is None:
        for ext in (".ogg", ".mp4", ".wav", ".mp3", ".webm"):
            cand = INBOX_MEDIA_DIR / f"dlg{int(dialog_id)}_msg{int(tg_mid)}{ext}"
            if cand.is_file() and cand.stat().st_size > 0:
                local_path = cand
                break

    if local_path is None and gateway is not None and hasattr(gateway, "download_message_media"):
        INBOX_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        ext = ".mp4" if mtype in ("video", "video_note") else ".ogg"
        dest = INBOX_MEDIA_DIR / f"dlg{int(dialog_id)}_msg{int(tg_mid)}{ext}"
        dl_res = await gateway.download_message_media(
            account["session_path"], peer_target, int(tg_mid), str(dest)
        )
        if isinstance(dl_res, dict) and dl_res.get("file_path"):
            actual = Path(dl_res["file_path"])
            if actual.is_file() and actual.stat().st_size > 0:
                local_path = actual
                rel_url = f"/media/inbox/{actual.name}"
                conn.execute(
                    "UPDATE messages SET media_url = ?, updated_at = ? WHERE id = ?",
                    (rel_url, utc_now(), int(msg["id"])),
                )

    if local_path is None or not local_path.is_file():
        raise LookupError("media")

    filename = str(msg.get("media_filename") or local_path.name)
    stt = await asyncio.to_thread(
        transcribe_media_whisper, local_path.read_bytes(), filename=filename
    )
    status = str(stt.get("status") or "error")
    text = stt.get("text")
    engine = stt.get("engine")
    now = utc_now()
    conn.execute(
        """
        UPDATE messages
        SET transcript_text = COALESCE(?, transcript_text),
            transcript_status = ?,
            transcript_engine = COALESCE(?, transcript_engine),
            updated_at = ?
        WHERE id = ?
        """,
        (text, status, engine, now, int(msg["id"])),
    )
    conn.commit()
    return {
        "ok": status == "done",
        "dialog_id": int(dialog_id),
        "message_id": int(msg["id"]),
        "telegram_message_id": msg.get("telegram_message_id"),
        "status": status,
        "text": text,
        "transcript_text": text,
        "transcript_status": status,
        "engine": engine,
        "transcript_engine": engine,
        "error": stt.get("error"),
    }
