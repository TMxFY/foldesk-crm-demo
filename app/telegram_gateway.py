import asyncio
from collections.abc import Mapping
import contextlib
import hashlib
import html
import inspect
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from typing import Any
import weakref
from abc import ABC, abstractmethod
from pathlib import Path
from urllib.parse import unquote, urlparse

from datetime import datetime, timezone

from app.db import DEFAULT_DB, INBOX_MEDIA_DIR, resolve_session, utc_now

logger = logging.getLogger(__name__)

_LIVE_STT_MEDIA_TYPES = ("voice", "video_note")
_LIVE_STT_MAX_MEDIA_BYTES = 10 * 1024 * 1024  # 10 MB
_LIVE_STT_DOWNLOAD_TIMEOUT = 12.0


def _has_stt_api_key() -> bool:
    return bool(
        (os.environ.get("GROQ_API_KEY") or "").strip()
        or (os.environ.get("OPENAI_API_KEY") or "").strip()
    )


def _extract_message_media_size(msg) -> int | None:
    doc = getattr(msg, "document", None) or getattr(getattr(msg, "media", None), "document", None)
    raw_size = getattr(doc, "size", None) if doc is not None else None
    if raw_size is None:
        file_obj = getattr(msg, "file", None)
        raw_size = getattr(file_obj, "size", None) if file_obj is not None else None
    if raw_size is None:
        return None
    try:
        return int(raw_size)
    except (TypeError, ValueError):
        return None


def _safe_live_media_ext(
    media_type: str, media_filename: str | None, media_mime: str | None
) -> str:
    if media_filename:
        suffix = Path(str(media_filename)).suffix.lower()
        if suffix in (".ogg", ".oga", ".mp4", ".wav", ".mp3", ".webm", ".m4a"):
            return suffix
    mime = str(media_mime or "").strip().lower()
    if "mp4" in mime or media_type == "video_note":
        return ".mp4"
    if "mpeg" in mime or "mp3" in mime:
        return ".mp3"
    if "wav" in mime:
        return ".wav"
    if "webm" in mime:
        return ".webm"
    return ".ogg"


def _should_use_global_db_fallback(session_path: str | None = None) -> bool:
    from app.runtime_config import is_ephemeral_runtime

    if os.environ.get("CRMTG_SKIP_GLOBAL_DB_FALLBACK") == "1":
        return False
    if is_ephemeral_runtime():
        return False
    if not DEFAULT_DB.exists():
        return False
    if session_path:
        sp = Path(session_path)
        if sp.is_absolute():
            try:
                db_root = DEFAULT_DB.resolve().parent.parent
                if not sp.resolve().is_relative_to(db_root):
                    return False
            except Exception:
                pass
    return True


def _utf16_span_to_char_span(text: str, offset: int, length: int) -> tuple[int, int]:
    if not text or length <= 0 or offset < 0:
        return (0, 0)
    has_surrogate = any(ord(ch) > 0xFFFF for ch in text)
    if not has_surrogate:
        start = min(len(text), max(0, offset))
        end = min(len(text), max(start, offset + length))
        return (start, end)
    u16_pos = 0
    char_start = None
    char_end = None
    target_end = offset + length
    for idx, ch in enumerate(text):
        if char_start is None and u16_pos >= offset:
            char_start = idx
        if char_end is None and u16_pos >= target_end:
            char_end = idx
            break
        u16_pos += 2 if ord(ch) > 0xFFFF else 1
    if char_start is None:
        char_start = len(text)
    if char_end is None:
        char_end = len(text)
    return (char_start, max(char_start, char_end))


def _sanitize_href(raw_url: str | None) -> str | None:
    url = str(raw_url or "").strip()
    if not url:
        return None
    low = url.lower()
    if low.startswith(("javascript:", "data:", "vbscript:")):
        return None
    if not low.startswith(("http://", "https://", "tg://", "mailto:")):
        url = f"https://{url}"
    return html.escape(url, quote=True)


def render_formatted_html(text: str | None, entities: list[dict] | str | None = None) -> str:
    if text is None or text == "":
        return ""
    s = str(text)
    parsed_entities: list[dict] = []
    if isinstance(entities, str) and entities.strip():
        try:
            loaded = json.loads(entities)
            if isinstance(loaded, list):
                parsed_entities = [e for e in loaded if isinstance(e, dict)]
        except Exception:
            parsed_entities = []
    elif isinstance(entities, list):
        parsed_entities = [e for e in entities if isinstance(e, dict)]

    if parsed_entities:
        spans: list[tuple[int, int, str, str, int]] = []
        for idx, ent in enumerate(parsed_entities):
            try:
                off = int(ent.get("offset", 0))
                ln = int(ent.get("length", 0))
            except (TypeError, ValueError):
                continue
            start, end = _utf16_span_to_char_span(s, off, ln)
            if start >= end:
                continue
            etype = str(ent.get("type") or "").strip().lower()
            open_tag = ""
            close_tag = ""
            if etype in ("bold", "messageentitybold"):
                open_tag, close_tag = "<strong>", "</strong>"
            elif etype in ("italic", "messageentityitalic"):
                open_tag, close_tag = "<em>", "</em>"
            elif etype in ("code", "messageentitycode"):
                open_tag, close_tag = "<code>", "</code>"
            elif etype in ("pre", "messageentitypre"):
                open_tag, close_tag = "<pre><code>", "</code></pre>"
            elif etype in ("blockquote", "messageentityblockquote"):
                open_tag, close_tag = "<blockquote>", "</blockquote>"
            elif etype in ("spoiler", "messageentityspoiler"):
                open_tag, close_tag = '<span class="tg-spoiler">', "</span>"
            elif etype in ("underline", "messageentityunderline"):
                open_tag, close_tag = "<u>", "</u>"
            elif etype in ("strikethrough", "strike", "messageentitystrike"):
                open_tag, close_tag = "<s>", "</s>"
            elif etype in ("text_link", "text_url", "messageentitytexturl"):
                safe_href = _sanitize_href(ent.get("url"))
                if safe_href:
                    open_tag = f'<a href="{safe_href}" target="_blank" rel="noopener">'
                    close_tag = "</a>"
            elif etype in ("url", "messageentityurl"):
                safe_href = _sanitize_href(ent.get("url") or s[start:end])
                if safe_href:
                    open_tag = f'<a href="{safe_href}" target="_blank" rel="noopener">'
                    close_tag = "</a>"
            if open_tag and close_tag:
                spans.append((start, end, open_tag, close_tag, idx))

        if spans:
            starts_at: dict[int, list[tuple[int, int, str, str, int]]] = {}
            for sp in spans:
                starts_at.setdefault(sp[0], []).append(sp)
            for pos_list in starts_at.values():
                pos_list.sort(key=lambda x: (-x[1], x[4]))

            out_parts: list[str] = []
            active: list[tuple[int, int, str, str, int]] = []
            for pos in range(len(s) + 1):
                if active:
                    still_open = []
                    to_close = []
                    for sp in active:
                        if sp[1] == pos:
                            to_close.append(sp)
                        else:
                            still_open.append(sp)
                    for sp in reversed(to_close):
                        out_parts.append(sp[3])
                    active = still_open
                if pos < len(s):
                    for sp in starts_at.get(pos, ()):
                        out_parts.append(sp[2])
                        active.append(sp)
                    out_parts.append(html.escape(s[pos]))
            while active:
                sp = active.pop()
                out_parts.append(sp[3])
            return "".join(out_parts)

    # Markdown & auto-link rendering when entities are empty
    placeholders: dict[str, str] = {}
    ph_seq = 0

    def _put_ph(rendered_html: str) -> str:
        nonlocal ph_seq
        ph_seq += 1
        key = f"\x00PH{ph_seq}\x00"
        placeholders[key] = rendered_html
        return key

    work = re.sub(
        r"```(?:[a-zA-Z0-9_+-]+\n)?([\s\S]*?)```",
        lambda m: _put_ph(f"<pre><code>{html.escape(m.group(1).strip())}</code></pre>"),
        s,
    )
    work = re.sub(
        r"`([^`\n]+)`",
        lambda m: _put_ph(f"<code>{html.escape(m.group(1))}</code>"),
        work,
    )
    work = re.sub(
        r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)",
        lambda m: (
            _put_ph(
                f'<a href="{_sanitize_href(m.group(2))}" target="_blank" rel="noopener">{html.escape(m.group(1))}</a>'
            )
            if _sanitize_href(m.group(2))
            else m.group(0)
        ),
        work,
    )

    def _replace_autolink(m: re.Match) -> str:
        raw_url = m.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,;:!?)":
            if raw_url[-1] == ")" and raw_url.count("(") >= raw_url.count(")"):
                break
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        safe_href = _sanitize_href(raw_url)
        if not safe_href:
            return m.group(0)
        return _put_ph(
            f'<a href="{safe_href}" target="_blank" rel="noopener">{html.escape(raw_url)}</a>'
        ) + trailing

    work = re.sub(r"https?://[^\s<>\"'\x00]+", _replace_autolink, work)
    work = html.escape(work)

    # Blockquotes (> quote at line start)
    lines = work.split("\n")
    out_lines: list[str] = []
    quote_buf: list[str] = []
    for line in lines:
        if line.startswith("&gt; ") or line == "&gt;" or line.startswith("&gt;"):
            q_content = line[5:] if line.startswith("&gt; ") else line[4:]
            quote_buf.append(q_content)
        else:
            if quote_buf:
                out_lines.append(f"<blockquote>{'<br>'.join(quote_buf)}</blockquote>")
                quote_buf = []
            out_lines.append(line)
    if quote_buf:
        out_lines.append(f"<blockquote>{'<br>'.join(quote_buf)}</blockquote>")
    work = "\n".join(out_lines)

    work = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", work, flags=re.DOTALL)
    work = re.sub(r"__(.+?)__", r"<em>\1</em>", work, flags=re.DOTALL)
    work = re.sub(r"~~(.+?)~~", r"<s>\1</s>", work, flags=re.DOTALL)
    work = re.sub(r"\|\|(.+?)\|\|", r'<span class="tg-spoiler">\1</span>', work, flags=re.DOTALL)

    for key, val in placeholders.items():
        work = work.replace(key, val)
    return work


def _extract_message_entities(msg) -> list[dict]:
    raw_entities = getattr(msg, "entities", None)
    if not raw_entities:
        return []
    type_map = {
        "MessageEntityBold": "bold",
        "MessageEntityItalic": "italic",
        "MessageEntityCode": "code",
        "MessageEntityPre": "pre",
        "MessageEntityTextUrl": "text_link",
        "MessageEntityUrl": "url",
        "MessageEntityBlockquote": "blockquote",
        "MessageEntitySpoiler": "spoiler",
        "MessageEntityUnderline": "underline",
        "MessageEntityStrike": "strikethrough",
    }
    out: list[dict] = []
    for ent in raw_entities:
        if isinstance(ent, dict):
            etype = str(ent.get("type") or "").strip()
            if not etype:
                continue
            item = {
                "type": etype,
                "offset": int(ent.get("offset", 0) or 0),
                "length": int(ent.get("length", 0) or 0),
            }
            if ent.get("url"):
                item["url"] = str(ent["url"])
            out.append(item)
            continue
        cls_name = ent.__class__.__name__
        etype = type_map.get(cls_name) or cls_name.removeprefix("MessageEntity").lower()
        try:
            offset = int(getattr(ent, "offset", 0) or 0)
            length = int(getattr(ent, "length", 0) or 0)
        except (TypeError, ValueError):
            continue
        item = {"type": etype, "offset": offset, "length": length}
        url = getattr(ent, "url", None)
        if url:
            item["url"] = str(url)
        out.append(item)
    return out


_SCHEDULE_WHEN_ONLINE = 0x7FFFFFFE


def _parse_schedule_date(schedule_date):
    if schedule_date is None:
        return None
    if isinstance(schedule_date, datetime):
        if schedule_date.tzinfo is None:
            return schedule_date.replace(tzinfo=timezone.utc)
        return schedule_date
    if isinstance(schedule_date, (int, float)):
        if int(schedule_date) == _SCHEDULE_WHEN_ONLINE:
            return _SCHEDULE_WHEN_ONLINE
        return datetime.fromtimestamp(float(schedule_date), tz=timezone.utc)
    raw = str(schedule_date).strip()
    if not raw:
        return None
    if raw.lower() in ("when_online", "when-online", "online"):
        return _SCHEDULE_WHEN_ONLINE
    norm = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise GatewayError("Некорректная дата отложенной отправки") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _format_schedule_date_label(parsed) -> str | None:
    if parsed is None:
        return None
    if parsed == _SCHEDULE_WHEN_ONLINE:
        return "when_online"
    if isinstance(parsed, datetime):
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return str(parsed)


def _decode_tg_waveform(raw_waveform, bars: int = 36) -> list[int] | None:
    if raw_waveform is None or bars <= 0:
        return None
    samples: list[float] = []
    if isinstance(raw_waveform, (list, tuple)):
        for item in raw_waveform:
            try:
                samples.append(float(item))
            except (TypeError, ValueError):
                continue
        if not samples:
            return None
        max_val = max(samples)
        scale_100 = max_val <= 31.0 and all(0.0 <= s <= 31.0 for s in samples)
        out: list[int] = []
        for idx in range(bars):
            start = (idx * len(samples)) // bars
            end = ((idx + 1) * len(samples)) // bars
            if end <= start:
                val = samples[min(len(samples) - 1, start)]
            else:
                val = max(samples[start:end])
            scaled = 15 + round((val / 31.0) * 85) if scale_100 else round(val)
            out.append(max(15, min(100, int(scaled))))
        return out
    if isinstance(raw_waveform, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(raw_waveform)
        if not raw_bytes:
            return None
        n_samples = (len(raw_bytes) * 8) // 5
        if n_samples <= 0:
            return None
        unpacked: list[int] = []
        for idx in range(n_samples):
            bit_offset = idx * 5
            byte_idx = bit_offset // 8
            shift = bit_offset % 8
            val = raw_bytes[byte_idx] >> shift
            if shift > 3 and byte_idx + 1 < len(raw_bytes):
                val |= raw_bytes[byte_idx + 1] << (8 - shift)
            unpacked.append(val & 0x1F)
        out = []
        for b in range(bars):
            start = (b * len(unpacked)) // bars
            end = ((b + 1) * len(unpacked)) // bars
            if end <= start:
                sample_val = unpacked[min(len(unpacked) - 1, start)]
            else:
                sample_val = max(unpacked[start:end])
            scaled = 15 + round((sample_val / 31.0) * 85)
            out.append(max(15, min(100, int(scaled))))
        return out
    return None


def _extract_message_media(msg) -> dict:
    media_type = getattr(msg, "media_type", None) or None
    media_mime = getattr(msg, "media_mime", None) or None
    media_filename = getattr(msg, "media_filename", None) or None
    media_waveform = _decode_tg_waveform(getattr(msg, "media_waveform", None))
    media_duration = getattr(msg, "media_duration", None)
    if media_duration is not None:
        try:
            media_duration = int(round(float(media_duration)))
        except (TypeError, ValueError):
            media_duration = None

    if getattr(msg, "sticker", None):
        media_type = "sticker"
    elif getattr(msg, "voice", None):
        media_type = "voice"
    elif getattr(msg, "video_note", None):
        media_type = "video_note"
    elif getattr(msg, "gif", None):
        media_type = media_type or "gif"
    elif getattr(msg, "photo", None) or getattr(getattr(msg, "media", None), "__class__", None).__name__ == "MessageMediaPhoto":
        media_type = media_type or "photo"
        media_mime = media_mime or "image/jpeg"

    doc = getattr(msg, "document", None) or getattr(getattr(msg, "media", None), "document", None)
    if doc is not None:
        if not media_mime:
            media_mime = getattr(doc, "mime_type", None) or None
        for attr in getattr(doc, "attributes", None) or []:
            cls_name = attr.__class__.__name__
            if cls_name == "DocumentAttributeSticker" or hasattr(attr, "stickerset"):
                media_type = "sticker"
            elif cls_name == "DocumentAttributeAnimated" and media_type != "sticker":
                media_type = "gif"
            elif getattr(attr, "voice", False) and media_type != "sticker":
                media_type = "voice"
            elif getattr(attr, "round_message", False) and media_type != "sticker":
                media_type = "video_note"
            elif cls_name == "DocumentAttributeAudio" and not media_type:
                media_type = "audio"
            elif cls_name == "DocumentAttributeVideo" and not media_type:
                media_type = "video"
            if media_waveform is None and getattr(attr, "waveform", None):
                media_waveform = _decode_tg_waveform(getattr(attr, "waveform", None))
            if getattr(attr, "duration", None) is not None and media_duration is None:
                try:
                    media_duration = int(round(float(getattr(attr, "duration"))))
                except (TypeError, ValueError):
                    pass
            if getattr(attr, "file_name", None) and not media_filename:
                media_filename = str(getattr(attr, "file_name"))
        lower_fname = (media_filename or "").strip().lower()
        lower_mime = (media_mime or "").strip().lower()
        if not media_type:
            if lower_mime == "application/x-tgsticker" or lower_fname.endswith(".tgs"):
                media_type = "sticker"
            elif lower_mime == "image/gif":
                media_type = "gif"
            elif getattr(msg, "audio", None):
                media_type = "audio"
            elif getattr(msg, "video", None):
                media_type = "video"
            elif media_mime:
                if media_mime.startswith("audio/ogg") and not media_filename:
                    media_type = "voice"
                elif media_mime.startswith("audio/"):
                    media_type = "audio"
                elif media_mime.startswith("video/"):
                    media_type = "video"
                elif media_mime.startswith("image/"):
                    media_type = "photo"
                else:
                    media_type = "document"
            else:
                media_type = "document"
    else:
        if not media_type:
            if getattr(msg, "audio", None):
                media_type = "audio"
            elif getattr(msg, "video", None):
                media_type = "video"

    file_obj = getattr(msg, "file", None)
    if file_obj is not None:
        if not media_mime:
            media_mime = getattr(file_obj, "mime_type", None) or None
        if not media_filename:
            media_filename = getattr(file_obj, "name", None) or None
        if media_duration is None and getattr(file_obj, "duration", None) is not None:
            try:
                media_duration = int(round(float(getattr(file_obj, "duration"))))
            except (TypeError, ValueError):
                pass

    return {
        "media_type": media_type,
        "media_mime": media_mime,
        "media_filename": media_filename,
        "media_duration": media_duration,
        "media_waveform": media_waveform,
    }


_ALLOW_PAYMENT_REQUIRED_RE = re.compile(r"ALLOW_PAYMENT_REQUIRED_(\d+)", re.IGNORECASE)
_PRIVACY_PREMIUM_REQUIRED_RE = re.compile(
    r"PRIVACY_PREMIUM_REQUIRED|PrivacyPremiumRequired", re.IGNORECASE
)


def parse_contact_requirement_error(exc_or_text: BaseException | str | None) -> dict | None:
    """Detect Telegram paid-Stars (ALLOW_PAYMENT_REQUIRED_<N>) or Premium-only errors with structured tags."""
    if exc_or_text is None:
        return None
    parts = [str(exc_or_text)]
    if isinstance(exc_or_text, BaseException):
        parts.append(exc_or_text.__class__.__name__)
        cause = getattr(exc_or_text, "__cause__", None)
        if cause is not None:
            parts.append(cause.__class__.__name__)
            parts.append(str(cause))
    blob = " ".join(p for p in parts if p)
    m_pay = _ALLOW_PAYMENT_REQUIRED_RE.search(blob)
    if m_pay:
        stars_amt = max(0, int(m_pay.group(1)))
        return {
            "kind": "paid_stars",
            "stars_amount": stars_amt,
            "error_tag": f"ALLOW_PAYMENT_REQUIRED_{stars_amt}",
        }
    if _PRIVACY_PREMIUM_REQUIRED_RE.search(blob):
        return {
            "kind": "premium_only",
            "stars_amount": 0,
            "error_tag": "PRIVACY_PREMIUM_REQUIRED",
        }
    return None


def _classify_tl_contact_requirement(req_obj) -> dict:
    if req_obj is None:
        return {"kind": "free", "stars_amount": 0}
    cls_name = type(req_obj).__name__
    raw_stars = getattr(req_obj, "stars_amount", None)
    if raw_stars is not None:
        try:
            stars_val = max(0, int(raw_stars))
        except (TypeError, ValueError):
            stars_val = 0
        if stars_val > 0 or "PaidMessages" in cls_name:
            return {"kind": "paid_stars", "stars_amount": stars_val}
    if "Premium" in cls_name:
        return {"kind": "premium_only", "stars_amount": 0}
    if "Empty" in cls_name:
        return {"kind": "free", "stars_amount": 0}
    return {"kind": "unknown", "stars_amount": 0}


def _tg_field(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return default


def _parse_tg_status_dt(raw_val: Any) -> datetime | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, datetime):
        return raw_val if raw_val.tzinfo is not None else raw_val.replace(tzinfo=timezone.utc)
    if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
        try:
            return datetime.fromtimestamp(float(raw_val), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw_val, str):
        text = raw_val.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def classify_tg_user_safety(
    user_obj: Any,
    *,
    full_user: Any = None,
    max_inactive_days: int = 30,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Classify a Telegram user entity for safe Step 1 outreach and reply-probability priority."""
    eff_full = getattr(full_user, "full_user", full_user) if full_user is not None else None
    raw_common = _tg_field(eff_full, "common_chats_count", default=None)
    if raw_common is None:
        raw_common = _tg_field(user_obj, "common_chats_count", default=0)
    try:
        common_chats_count = max(0, int(raw_common or 0))
    except (TypeError, ValueError):
        common_chats_count = 0

    personal_ch_val = _tg_field(eff_full, "personal_channel_id", "personal_channel", default=None)
    if personal_ch_val is None:
        personal_ch_val = _tg_field(user_obj, "personal_channel_id", "personal_channel", default=None)
    has_personal_channel = bool(personal_ch_val)

    def _result(
        *,
        safe: bool,
        bucket: str,
        skip_reason: str = "",
        priority: int = 0,
        last_seen_days: float | None = None,
    ) -> dict[str, Any]:
        eff_prio = int(priority)
        if safe:
            if common_chats_count > 0:
                eff_prio += 20
            if has_personal_channel:
                eff_prio += 10
        return {
            "safe": bool(safe),
            "bucket": bucket,
            "skip_reason": skip_reason,
            "priority": eff_prio,
            "last_seen_days": last_seen_days,
            "common_chats_count": common_chats_count,
            "has_personal_channel": has_personal_channel,
        }

    if user_obj is None:
        return _result(safe=True, bucket="unknown", priority=50)

    obj_cls_name = type(user_obj).__name__
    if (
        obj_cls_name in ("Channel", "Chat", "InputPeerChannel", "InputPeerChat")
        or bool(_tg_field(user_obj, "broadcast", "megagroup", default=False))
    ):
        return _result(safe=False, bucket="non_user", skip_reason="tg_non_user_peer", priority=0)

    for flag_names, bucket_name, reason in (
        (("deleted",), "deleted", "tg_deleted_user"),
        (("bot", "is_bot"), "bot", "tg_bot_user"),
        (("scam", "is_scam"), "scam", "tg_scam_user"),
        (("fake", "is_fake"), "fake", "tg_fake_user"),
        (("restricted",), "restricted", "tg_restricted_user"),
    ):
        if bool(_tg_field(user_obj, *flag_names, default=False)):
            return _result(safe=False, bucket=bucket_name, skip_reason=reason, priority=0)

    try:
        eff_max_days = max(1, int(max_inactive_days))
    except (TypeError, ValueError):
        eff_max_days = 30

    st_obj = _tg_field(user_obj, "status", default=None)
    if st_obj is None:
        return _result(safe=False, bucket="empty", skip_reason="tg_long_time_ago", priority=0)

    if isinstance(st_obj, str):
        st_token = st_obj.strip().lower()
    else:
        st_token = type(st_obj).__name__.lower()

    if st_token in ("userstatusonline", "online"):
        return _result(safe=True, bucket="online", priority=100)
    if st_token in ("userstatusrecently", "recently"):
        return _result(safe=True, bucket="recently", priority=85)
    if st_token in ("userstatuslastweek", "last_week", "lastweek"):
        return _result(safe=True, bucket="last_week", priority=65)
    if st_token in ("userstatuslastmonth", "last_month", "lastmonth"):
        if eff_max_days >= 30:
            return _result(safe=True, bucket="last_month", priority=25)
        return _result(
            safe=False,
            bucket="last_month",
            skip_reason="tg_last_month_inactive",
            priority=0,
        )
    if st_token in ("userstatusempty", "empty"):
        return _result(safe=False, bucket="empty", skip_reason="tg_long_time_ago", priority=0)

    if st_token in ("userstatusoffline", "offline"):
        was_raw = _tg_field(st_obj, "was_online", default=None)
        if was_raw is None:
            was_raw = _tg_field(user_obj, "was_online", default=None)
        was_dt = _parse_tg_status_dt(was_raw)
        if was_dt is None:
            return _result(safe=True, bucket="unknown", priority=50)
        ref_now = now_utc or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        else:
            ref_now = ref_now.astimezone(timezone.utc)
        delta_days = max(0.0, (ref_now - was_dt).total_seconds() / 86400.0)
        rounded_days = round(delta_days, 2)
        if delta_days <= float(eff_max_days):
            prio = max(30, min(95, int(round(95.0 - min(65.0, delta_days * 2.0)))))
            return _result(
                safe=True,
                bucket="offline_recent",
                priority=prio,
                last_seen_days=rounded_days,
            )
        return _result(
            safe=False,
            bucket="stale",
            skip_reason=f"tg_stale_last_seen:{int(delta_days)}d",
            priority=0,
            last_seen_days=rounded_days,
        )

    return _result(safe=True, bucket="unknown", priority=50)


class GatewayError(Exception):
    def __init__(
        self,
        message: str = "",
        *,
        error: str | None = None,
        error_tag: str | None = None,
        contact_requirement: dict | None = None,
    ):
        super().__init__(message)
        self.error = error or error_tag
        self.error_tag = error_tag or error
        self.contact_requirement = contact_requirement


class TelegramGateway(ABC):
    @abstractmethod
    async def request_code(self, phone: str, session_path: str) -> str:
        """Send a login code. Return phone_code_hash."""

    @abstractmethod
    async def confirm_code(
        self, phone: str, code: str, phone_code_hash: str, session_path: str
    ) -> dict:
        """Return status connected or pending_password, plus profile on success."""

    @abstractmethod
    async def confirm_password(self, password: str, session_path: str) -> dict:
        """Finish 2FA. Return status connected and profile."""

    @abstractmethod
    async def search_dialogs(self, session_path: str, query: str, limit: int = 30) -> list:
        """User dialogs only. A query starting with @ resolves that username."""

    async def get_requirements_to_contact(
        self, session_path: str, usernames_or_peers: list[str]
    ) -> dict[str, dict]:
        """Pre-flight check whether peers require Telegram Premium or Paid Stars ($0 policy)."""
        return {
            str(p): {"kind": "unknown", "stars_amount": 0}
            for p in (usernames_or_peers or [])
        }

    async def send_message(
        self,
        session_path: str,
        peer_id: int,
        text: str,
        reply_to=None,
        image_path: str | None = None,
        schedule_date=None,
    ) -> dict:
        raise GatewayError("Отправка не подключена")

    async def send_message_by_phone(
        self,
        session_path: str,
        phone: str,
        text: str,
        *,
        first_name: str = "",
        image_path: str | None = None,
        allow_import_contacts: bool = True,
    ) -> dict:
        raise GatewayError("Отправка по телефону не подключена")

    async def edit_message(
        self, session_path: str, peer_id, telegram_message_id: int, text: str
    ) -> dict:
        raise GatewayError("Редактирование не подключено")

    async def send_media_message(
        self,
        session_path: str,
        peer_id,
        file_path: str,
        *,
        media_type: str = "document",
        caption: str = "",
        reply_to=None,
        duration: int | None = None,
        schedule_date=None,
    ) -> dict:
        raise GatewayError("Отправка медиа не подключена")

    async def send_reaction(
        self, session_path: str, peer_id, msg_id: int, emoji: str | None
    ) -> dict:
        raise GatewayError("Реакции не подключены")

    async def forward_message(
        self, session_path: str, from_peer_id, msg_id: int, to_peer_id
    ) -> dict:
        raise GatewayError("Пересылка не подключена")

    async def delete_message(
        self, session_path: str, peer_id, msg_id: int, revoke: bool = True
    ) -> dict:
        raise GatewayError("Удаление не подключено")

    async def pin_message(
        self, session_path: str, peer_id, msg_id: int, unpin: bool = False
    ) -> dict:
        raise GatewayError("Закрепление не подключено")

    async def send_typing_action(
        self, session_path: str, peer_id, action: str = "typing"
    ) -> dict:
        raise GatewayError("Статус набора не подключён")

    async def download_message_media(
        self, session_path: str, peer_id, telegram_message_id: int, dest_path: str
    ) -> dict | None:
        return None

    async def download_profile_photo(
        self, session_path: str, peer_id: int | str, dest_path: str
    ) -> str | None:
        return None

    async def fetch_peer_profile(
        self,
        session_path: str,
        peer_id: int | str,
        *,
        username: str | None = None,
    ) -> dict | None:
        return None

    async def inspect_recipient_safety(
        self,
        session_path: str,
        target,
        *,
        max_inactive_days: int = 30,
    ) -> dict[str, Any]:
        """Pre-send safety & activity classification; fail-open by default."""
        del session_path, target, max_inactive_days
        return {
            "safe": True,
            "bucket": "unknown",
            "skip_reason": "",
            "priority": 50,
            "last_seen_days": None,
            "common_chats_count": 0,
            "has_personal_channel": False,
        }

    async def fetch_messages(self, session_path: str, peer_id: int, limit: int = 50) -> list:
        """Last personal-dialog messages, oldest first. Not groups or channels."""
        raise GatewayError("История не подключена")

    async def fetch_peer_read_outbox_max_id(
        self, session_path: str, peer_id
    ) -> int | None:
        """Best-effort live fetch of Telegram dialog read_outbox_max_id for a peer."""
        return None

    async def watch_private(
        self, session_path: str, on_message, on_read=None, on_outgoing=None
    ) -> None:
        """Listen until cancelled. Deliver incoming private messages to on_message."""
        raise GatewayError("Живые входящие не подключены")

    async def mark_dialog_read(
        self, session_path: str, peer_id: int, max_id: int | None = None
    ) -> bool:
        """Acknowledge incoming private messages as read in Telegram if supported."""
        return False

    async def load_inbox(self, session_path: str, limit: int = 30) -> list:
        """Private dialogs already on the account. Not search, not groups or channels."""
        raise GatewayError("Список входящих не подключён")

    async def session_health(self, session_path: str) -> dict:
        """Probe a saved session. Return health and last_error. Do not log in again."""
        raise GatewayError("Проверка сессии не подключена")

    async def probe_spambot(
        self, session_path: str, *, now_utc: datetime | None = None
    ) -> dict:
        """Send /start to @SpamBot to lift expired soft limits and check restriction state."""
        return {
            "ok": False,
            "limited": None,
            "limited_until_utc": None,
            "is_expired_limit": False,
            "expired_limit_cleared": False,
            "reply_text": "",
        }

    async def list_folders(self, session_path: str) -> list:
        """Own Telegram folders. Not members of groups or channels."""
        raise GatewayError("Папки не подключены")

    async def folder_peers(self, session_path: str, telegram_folder_id: int) -> list:
        """Personal dialogs already listed in one own folder."""
        raise GatewayError("Папки не подключены")

    async def list_groups(self, session_path: str, limit: int = 0) -> list[dict]:
        """Own Telegram groups and channels only (personal user DMs excluded)."""
        raise GatewayError("Группы не подключены")


CHAT_TYPE_REASON = (
    "В папке стоят типы чатов или ссылки-приглашения. Уберите их в Telegram."
)


def _filter_title(item) -> str:
    title = getattr(item, "title", "") or ""
    text = getattr(title, "text", None)
    if text is not None:
        title = text
    if isinstance(title, bytes):
        title = title.decode("utf-8", "replace")
    return str(title).strip()


def _folder_block_reason(item) -> str | None:
    # Contacts/Groups/Bots and chatlists with invite links are not an explicit people list.
    if item.__class__.__name__ == "DialogFilterChatlist":
        return CHAT_TYPE_REASON
    flags = ("contacts", "non_contacts", "groups", "broadcasts", "bots")
    if any(getattr(item, flag, None) for flag in flags):
        return CHAT_TYPE_REASON
    return None


SESSION_HEALTH = ("active", "offline", "unauthorized", "banned", "frozen")


def _clip_error(exc) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text[:500]


_SPAMBOT_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "янв": 1,
    "января": 1,
    "feb": 2,
    "february": 2,
    "фев": 2,
    "февраля": 2,
    "mar": 3,
    "march": 3,
    "мар": 3,
    "марта": 3,
    "apr": 4,
    "april": 4,
    "апр": 4,
    "апреля": 4,
    "may": 5,
    "мая": 5,
    "май": 5,
    "jun": 6,
    "june": 6,
    "июн": 6,
    "июня": 6,
    "jul": 7,
    "july": 7,
    "июл": 7,
    "июля": 7,
    "aug": 8,
    "august": 8,
    "авг": 8,
    "августа": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "сен": 9,
    "сент": 9,
    "сентября": 9,
    "oct": 10,
    "october": 10,
    "окт": 10,
    "октября": 10,
    "nov": 11,
    "november": 11,
    "ноя": 11,
    "нояб": 11,
    "ноября": 11,
    "dec": 12,
    "december": 12,
    "дек": 12,
    "декабря": 12,
}

_SPAMBOT_UNTIL_DMY_RE = re.compile(
    r"(?:until|до|до\s*—?|—\s*до)\s+(\d{1,2})\s+([A-Za-zА-Яа-яЁё]+)\.?\s+(\d{4})(?:[, ]+|\s+в\s+)(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:UTC|GMT)?",
    re.IGNORECASE,
)
_SPAMBOT_UNTIL_ISO_RE = re.compile(
    r"(?:until|до)\s+(\d{4})-(\d{2})-(\d{2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:UTC|GMT|Z)?",
    re.IGNORECASE,
)


def _resolve_month_token(token: str) -> int | None:
    clean = token.strip().rstrip(".").casefold()
    if clean in _SPAMBOT_MONTHS:
        return _SPAMBOT_MONTHS[clean]
    if len(clean) >= 3 and clean[:3] in _SPAMBOT_MONTHS:
        return _SPAMBOT_MONTHS[clean[:3]]
    if len(clean) >= 4 and clean[:4] in _SPAMBOT_MONTHS:
        return _SPAMBOT_MONTHS[clean[:4]]
    return None


def _parse_spambot_until_dt(text: str | None) -> datetime | None:
    if not text:
        return None
    m_dmy = _SPAMBOT_UNTIL_DMY_RE.search(text)
    if m_dmy:
        day = int(m_dmy.group(1))
        month = _resolve_month_token(m_dmy.group(2))
        year = int(m_dmy.group(3))
        hour = int(m_dmy.group(4))
        minute = int(m_dmy.group(5))
        second = int(m_dmy.group(6) or 0)
        if month is not None:
            try:
                return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
            except ValueError:
                pass
    m_iso = _SPAMBOT_UNTIL_ISO_RE.search(text)
    if m_iso:
        try:
            return datetime(
                int(m_iso.group(1)),
                int(m_iso.group(2)),
                int(m_iso.group(3)),
                int(m_iso.group(4)),
                int(m_iso.group(5)),
                int(m_iso.group(6) or 0),
                tzinfo=timezone.utc,
            )
        except ValueError:
            pass
    return None


def parse_spambot_details(
    text: str | None, *, now_utc: datetime | None = None
) -> dict:
    raw = (text or "").strip()
    blob = raw.casefold()
    if not blob:
        return {
            "limited": None,
            "limited_until_utc": None,
            "is_expired_limit": False,
        }

    eff_now = now_utc if isinstance(now_utc, datetime) else datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    else:
        eff_now = eff_now.astimezone(timezone.utc)

    until_dt = _parse_spambot_until_dt(raw)
    until_iso = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if until_dt is not None else None

    has_clean_phrase = any(
        phrase in blob
        for phrase in (
            "no limits are currently applied",
            "free as a bird",
            "аккаунт свободен",
            "свободен от каких-либо ограничений",
            "ограничений на ваш аккаунт сейчас нет",
            "свободны как птица",
            "обліковий запис вільний",
            "обмежень немає",
            "вільні як птах",
        )
    )
    has_limit_phrase = any(
        phrase in blob
        for phrase in (
            "your account is now limited",
            "while the account is limited",
            "limited until",
            "currently limited",
            "only send messages to mutual contacts",
            "account was blocked for violations",
            "наложены ограничения",
            "пока действуют ограничения",
            "писать первым вы пока не можете",
            "ваш аккаунт временно ограничен",
            "аккаунт ограничен",
            "ограничения будут сняты",
            "обліковий запис обмежено",
            "hesabınız şu anda sınırlandırılmıştır",
        )
    )

    if until_dt is not None:
        if until_dt <= eff_now:
            return {
                "limited": False,
                "limited_until_utc": until_iso,
                "is_expired_limit": True,
            }
        return {
            "limited": True,
            "limited_until_utc": until_iso,
            "is_expired_limit": False,
        }

    if has_limit_phrase:
        return {
            "limited": True,
            "limited_until_utc": None,
            "is_expired_limit": False,
        }
    if has_clean_phrase:
        return {
            "limited": False,
            "limited_until_utc": None,
            "is_expired_limit": False,
        }
    return {
        "limited": None,
        "limited_until_utc": None,
        "is_expired_limit": False,
    }


def _parse_spambot_reply(
    text: str | None, *, now_utc: datetime | None = None
) -> bool | None:
    return parse_spambot_details(text, now_utc=now_utc)["limited"]


def _classify_session_error(exc: Exception) -> dict:
    text = _clip_error(exc)
    blob = f"{exc.__class__.__name__} {text}".casefold()
    if "frozen" in blob:
        return {"health": "frozen", "last_error": text}
    try:
        from telethon import errors
    except Exception:
        errors = None
    if errors is not None and isinstance(
        exc, (errors.UserDeactivatedBanError, errors.PhoneNumberBannedError)
    ):
        return {"health": "banned", "last_error": text}
    if errors is not None and isinstance(
        exc,
        (
            errors.UnauthorizedError,
            errors.AuthKeyError,
            errors.UserDeactivatedError,
            getattr(errors, "ConnectionLayerInvalidError", errors.UnauthorizedError),
        ),
    ):
        return {"health": "unauthorized", "last_error": text}
    if (
        "auth_key_unregistered" in blob
        or "authkeyunregistered" in blob
        or "sessionrevoked" in blob
        or "session_revoked" in blob
        or "userdeactivated" in blob
        or "connectionlayerinvalid" in blob
        or "invokewithlayer" in blob
        or "authorization key" in blob
        or "two different ip addresses" in blob
    ):
        return {"health": "unauthorized", "last_error": "Сессия сброшена Telegram — войдите заново"}
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return {"health": "offline", "last_error": text or "Нет связи"}
    if errors is not None and isinstance(exc, errors.TimedOutError):
        return {"health": "offline", "last_error": text or "Нет связи"}
    return {"health": "offline", "last_error": text or "Не удалось проверить сессию"}


def _is_tg_safety_propagating_error(exc: Exception) -> tuple[bool, bool]:
    """Return (should_propagate, is_session_auth_error) for FloodWait / auth errors in inspect_recipient_safety."""
    blob = f"{exc.__class__.__name__} {exc}".casefold()
    try:
        from telethon import errors as tl_errors
    except Exception:
        tl_errors = None
    flood_cls = getattr(tl_errors, "FloodWaitError", None) if tl_errors is not None else None
    if (flood_cls is not None and isinstance(exc, flood_cls)) or "floodwait" in blob or "a wait of " in blob:
        return True, False
    sess_health = _classify_session_error(exc).get("health")
    if sess_health in ("unauthorized", "banned", "frozen"):
        return True, True
    if any(
        tok in blob
        for tok in (
            "authkeyunregistered",
            "auth_key_unregistered",
            "userdeactivated",
            "user_deactivated",
            "sessionrevoked",
            "session_revoked",
        )
    ):
        return True, True
    return False, False


_TELEGRAM_DC_IPV4: dict[int, tuple[str, int]] = {
    1: ("149.154.175.53", 443),
    2: ("149.154.167.50", 443),
    3: ("149.154.175.100", 443),
    4: ("149.154.167.91", 443),
    5: ("91.108.56.130", 443),
}


def extract_string_session_from_sqlite(path: Path) -> str | None:
    if not path:
        return None
    try:
        import ipaddress
        from telethon.crypto import AuthKey
        from telethon.sessions import StringSession

        p = Path(path)
        if not p.exists() or not p.is_file():
            return None
        with contextlib.closing(sqlite3.connect(p)) as sconn:
            cols = {str(r[1]) for r in sconn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "dc_id" not in cols or "auth_key" not in cols:
                return None
            if "server_address" in cols and "port" in cols:
                row = sconn.execute(
                    "SELECT dc_id, server_address, port, auth_key FROM sessions WHERE auth_key IS NOT NULL AND length(auth_key) = 256 LIMIT 1"
                ).fetchone()
            else:
                row = sconn.execute(
                    "SELECT dc_id, NULL, NULL, auth_key FROM sessions WHERE auth_key IS NOT NULL AND length(auth_key) = 256 LIMIT 1"
                ).fetchone()
            if not row or not row[3]:
                return None
            key_bytes = bytes(row[3])
            if len(key_bytes) != 256:
                return None
            dc_id = int(row[0] or 2)
            default_ip, default_port = _TELEGRAM_DC_IPV4.get(dc_id, ("149.154.167.50", 443))
            raw_ip = str(row[1] or "").strip()
            ip = default_ip
            if raw_ip:
                try:
                    if isinstance(ipaddress.ip_address(raw_ip), ipaddress.IPv4Address):
                        ip = raw_ip
                except ValueError:
                    ip = default_ip
            try:
                port = int(row[2]) if row[2] else default_port
            except (TypeError, ValueError):
                port = default_port
            ss = StringSession()
            ss.set_dc(dc_id, ip, port)
            ss.auth_key = AuthKey(key_bytes)
            saved = ss.save()
            return saved or None
    except Exception:
        return None


def extract_auth_key_sha256_from_string(session_string: str | None) -> str | None:
    raw = str(session_string or "").strip()
    if not raw:
        return None
    try:
        from telethon.sessions import StringSession

        ss = StringSession(raw)
        ak = getattr(ss, "auth_key", None)
        key = getattr(ak, "key", None) if ak is not None else None
        if key and len(bytes(key)) == 256:
            return hashlib.sha256(bytes(key)).hexdigest()
    except Exception:
        return None
    return None


def extract_auth_key_sha256_from_sqlite(path: Path) -> str | None:
    if not path:
        return None
    try:
        p = Path(path)
        if not p.exists() or not p.is_file():
            return None
        with contextlib.closing(sqlite3.connect(p)) as sconn:
            row = sconn.execute(
                "SELECT auth_key FROM sessions WHERE auth_key IS NOT NULL AND length(auth_key) = 256 LIMIT 1"
            ).fetchone()
            if row and row[0] and len(bytes(row[0])) == 256:
                return hashlib.sha256(bytes(row[0])).hexdigest()
    except Exception:
        return None
    return None


def write_sqlite_session_from_string(session_string: str, dest_path: Path) -> bytes | None:
    """Atomically materialize a canonical Telethon SQLite .session file from StringSession."""
    raw = str(session_string or "").strip()
    if not raw or not dest_path:
        return None
    try:
        from telethon.crypto import AuthKey
        from telethon.sessions import SQLiteSession, StringSession

        ss = StringSession(raw)
        ak = getattr(ss, "auth_key", None)
        key = getattr(ak, "key", None) if ak is not None else None
        if not key or len(bytes(key)) != 256:
            return None
        dc_id = int(getattr(ss, "dc_id", 2) or 2)
        default_ip, default_port = _TELEGRAM_DC_IPV4.get(dc_id, ("149.154.167.50", 443))
        server_address = str(getattr(ss, "server_address", "") or default_ip).strip() or default_ip
        port = int(getattr(ss, "port", default_port) or default_port)

        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".tmp_sess_", suffix=".session", dir=str(target.parent)
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            sq = SQLiteSession(str(tmp_path))
            try:
                sq.set_dc(dc_id, server_address, port)
                sq.auth_key = AuthKey(bytes(key))
                sq.save()
            finally:
                sq.close()
            for suffix in ("-journal", "-wal", "-shm"):
                tmp_side = tmp_path.with_name(tmp_path.name + suffix)
                if tmp_side.exists():
                    tmp_side.unlink(missing_ok=True)
            os.replace(str(tmp_path), str(target))
            for suffix in ("-journal", "-wal", "-shm"):
                sidecar = target.with_name(target.name + suffix)
                if sidecar.exists():
                    sidecar.unlink(missing_ok=True)
            return target.read_bytes()
        except Exception:
            tmp_path.unlink(missing_ok=True)
            for suffix in ("-journal", "-wal", "-shm"):
                tmp_side = tmp_path.with_name(tmp_path.name + suffix)
                if tmp_side.exists():
                    tmp_side.unlink(missing_ok=True)
            raise
    except Exception:
        return None


def _normalize_phone_e164(raw_phone: str | None) -> str:
    text = str(raw_phone or "").strip()
    if not text:
        return ""
    if text.startswith("00"):
        digits = re.sub(r"\D", "", text[2:])
    else:
        digits = re.sub(r"\D", "", text)
    if 7 <= len(digits) <= 15:
        return f"+{digits}"
    return ""


def _validate_phone_send_inputs(
    phone: str, text: str, *, first_name: str = "", image_path: str | None = None
) -> tuple[str, str, str | None, str]:
    body = (text or "").strip()
    clean_img = (image_path or "").strip() or None
    if not body and not clean_img:
        raise GatewayError("Напишите сообщение")
    e164 = _normalize_phone_e164(phone)
    if not e164:
        raise GatewayError("Некорректный номер телефона")
    contact_first = (first_name or "").strip() or "Contact"
    return body, e164, clean_img, contact_first


def _person_name(user) -> str:
    first = getattr(user, "first_name", None) or ""
    last = getattr(user, "last_name", None) or ""
    return " ".join(part for part in (first, last) if part).strip()


def _stamp(sent) -> str:
    if sent is None:
        return utc_now()
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return sent.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def listening_event(gateway, session_path: str) -> asyncio.Event:
    events = getattr(gateway, "_listening", None)
    if events is None:
        events = {}
        gateway._listening = events
    event = events.get(session_path)
    if event is None:
        event = asyncio.Event()
        events[session_path] = event
    return event


def _private_incoming(message) -> bool:
    if not isinstance(message, dict):
        return False
    if message.get("is_group"):
        return False
    if (message.get("peer_type") or "user") != "user":
        return False
    if (message.get("direction") or "in") != "in":
        return False
    return message.get("telegram_user_id") is not None


def _private_outgoing(message) -> bool:
    if not isinstance(message, dict):
        return False
    if message.get("is_group"):
        return False
    if (message.get("peer_type") or "user") != "user":
        return False
    if (message.get("direction") or "") != "out":
        return False
    return message.get("telegram_user_id") is not None


def _inbox_limit(limit) -> int:
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 30
    if cap < 1:
        cap = 1
    return min(cap, 500)


_SERVICE_PEER_IDS = frozenset((777000, 178220800, 1271266957, 93372553))


def _is_blocked_private_peer(
    peer_id_val: int | None,
    username: str | None = None,
    *,
    is_self: bool = False,
    is_bot: bool = False,
) -> bool:
    if is_self or is_bot:
        return True
    if peer_id_val is not None:
        if int(peer_id_val) <= 0 or int(peer_id_val) in _SERVICE_PEER_IDS:
            return True
    clean_uname = str(username or "").strip().lstrip("@").lower()
    if clean_uname == "replies":
        return True
    if len(clean_uname) >= 4 and clean_uname.endswith("bot"):
        return True
    return False


def _history_limit(limit) -> int:
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 50
    if cap < 1:
        cap = 1
    return min(cap, 50)


_PROXY_PRESET_COUNTRIES = {
    "eu_residential": "de",
    "us_dedicated": "us",
    "cis_mobile": "kz",
}

_PHONE_PREFIX_COUNTRIES = (
    # 3-digit prefixes first (longest-prefix match)
    ("381", "rs"),
    ("380", "ua"),
    ("375", "by"),
    ("374", "am"),
    ("995", "ge"),
    ("994", "az"),
    ("996", "kg"),
    ("998", "uz"),
    ("992", "tj"),
    ("993", "tm"),
    ("373", "md"),
    ("371", "lv"),
    ("372", "ee"),
    ("370", "lt"),
    ("971", "ae"),
    ("972", "il"),
    ("351", "pt"),
    ("420", "cz"),
    ("358", "fi"),
    ("385", "hr"),
    ("382", "me"),
    ("359", "bg"),
    # 2-digit prefixes
    ("77", "kz"),
    ("44", "gb"),
    ("49", "de"),
    ("33", "fr"),
    ("31", "nl"),
    ("34", "es"),
    ("39", "it"),
    ("48", "pl"),
    ("90", "tr"),
    ("62", "id"),
    ("55", "br"),
    ("43", "at"),
    ("41", "ch"),
    ("46", "se"),
    ("47", "no"),
    ("45", "dk"),
    ("40", "ro"),
    ("36", "hu"),
    ("30", "gr"),
    ("61", "au"),
    ("81", "jp"),
    ("82", "kr"),
    ("65", "sg"),
    ("91", "in"),
    ("52", "mx"),
    ("54", "ar"),
    # 1-digit prefixes
    # Direct MTProto TCP to Telegram DCs is blocked/throttled by TSPU on Russian residential ISPs;
    # route +7 numbers via CIS Kazakhstan residential nodes by default.
    ("7", "kz"),
    ("1", "us"),
)

CURATED_DEVICE_PROFILES: tuple[dict[str, str], ...] = (
    {
        "device_model": "MacBookPro18,3",
        "system_version": "macOS 14.5",
        "app_version": "5.12.3 macOS",
        "lang_code": "en",
        "system_lang_code": "en-US",
    },
    {
        "device_model": "MacBookAir10,1",
        "system_version": "macOS 14.6",
        "app_version": "5.12.1 macOS",
        "lang_code": "en",
        "system_lang_code": "en-GB",
    },
    {
        "device_model": "Mac14,9",
        "system_version": "macOS 15.1",
        "app_version": "5.13.0 macOS",
        "lang_code": "en",
        "system_lang_code": "en-US",
    },
    {
        "device_model": "Mac15,6",
        "system_version": "macOS 15.2",
        "app_version": "5.13.1 macOS",
        "lang_code": "ru",
        "system_lang_code": "ru-RU",
    },
    {
        "device_model": "iMac21,1",
        "system_version": "macOS 14.7",
        "app_version": "5.12.2 macOS",
        "lang_code": "en",
        "system_lang_code": "en-US",
    },
    {
        "device_model": "ThinkPad X1 Carbon Gen 11",
        "system_version": "Windows 11",
        "app_version": "5.12.3 x64",
        "lang_code": "en",
        "system_lang_code": "en-US",
    },
    {
        "device_model": "Dell XPS 13 9320",
        "system_version": "Windows 11",
        "app_version": "5.13.0 x64",
        "lang_code": "en",
        "system_lang_code": "en-GB",
    },
    {
        "device_model": "HP Spectre x360 14",
        "system_version": "Windows 11",
        "app_version": "5.12.1 x64",
        "lang_code": "ru",
        "system_lang_code": "ru-RU",
    },
    {
        "device_model": "ASUS Zenbook 14 OLED",
        "system_version": "Windows 11",
        "app_version": "5.13.1 x64",
        "lang_code": "en",
        "system_lang_code": "en-US",
    },
    {
        "device_model": "Surface Laptop 5",
        "system_version": "Windows 11",
        "app_version": "5.12.2 x64",
        "lang_code": "en",
        "system_lang_code": "en-US",
    },
    {
        "device_model": "Mac14,2",
        "system_version": "macOS 14.4",
        "app_version": "5.11.4 macOS",
        "lang_code": "en",
        "system_lang_code": "en-US",
    },
    {
        "device_model": "Lenovo Yoga Slim 7",
        "system_version": "Windows 11",
        "app_version": "5.11.4 x64",
        "lang_code": "en",
        "system_lang_code": "en-US",
    },
)


def deterministic_device_profile(account_id: int | None) -> dict[str, str]:
    if account_id is None:
        return dict(CURATED_DEVICE_PROFILES[0])
    try:
        idx = (abs(int(account_id)) - 1) % len(CURATED_DEVICE_PROFILES) if int(account_id) != 0 else 0
    except (TypeError, ValueError):
        idx = 0
    return dict(CURATED_DEVICE_PROFILES[idx])


def classify_proxy_mode(
    proxy_url: str | None, *, nodemaven_configured: bool = False
) -> str:
    """Classify an account's effective proxy mode: rotating_nodemaven | static_isp | direct."""
    raw = str(proxy_url or "").strip()
    low = raw.lower()
    if low in ("direct", "none", "off"):
        return "direct"
    if not raw:
        return "rotating_nodemaven" if nodemaven_configured else "direct"
    if (
        low == "auto"
        or low in _PROXY_PRESET_COUNTRIES
        or low.startswith(("nodemaven:", "country-"))
        or (len(low) == 2 and low.isalpha())
    ):
        return "rotating_nodemaven" if nodemaven_configured else "direct"
    if "nodemaven.com" in low or ("-sid-" in low and "-ttl-" in low):
        return "rotating_nodemaven"
    if _parse_proxy_for_telethon(raw) is not None:
        return "static_isp"
    return "rotating_nodemaven" if nodemaven_configured else "direct"


def infer_proxy_country(
    phone: str | None = None,
    preset: str | None = None,
    default_country: str = "us",
) -> str:
    fallback = (default_country or "us").strip().lower() or "us"
    raw_preset = (preset or "").strip().lower()
    if raw_preset in _PROXY_PRESET_COUNTRIES:
        return _PROXY_PRESET_COUNTRIES[raw_preset]
    if raw_preset.startswith("country-") and len(raw_preset) == 10:
        return raw_preset.split("-", 1)[1]
    if raw_preset.startswith("nodemaven:") and len(raw_preset.split(":", 1)[1]) == 2:
        return raw_preset.split(":", 1)[1]
    if len(raw_preset) == 2 and raw_preset.isalpha():
        return raw_preset

    digits = re.sub(r"\D", "", str(phone or ""))
    if digits:
        for prefix, iso in _PHONE_PREFIX_COUNTRIES:
            if digits.startswith(prefix):
                return iso
    return fallback


def _normalize_nodemaven_ttl(ttl_val: str | int | None) -> str:
    raw = str(ttl_val or "").strip().lower()
    if not raw or raw == "86400":
        return "24h"
    if raw.isdigit():
        secs = int(raw)
        if secs >= 3600:
            return f"{max(1, min(24, secs // 3600))}h"
        return f"{max(1, secs // 60)}m"
    if re.fullmatch(r"\d+[smhd]", raw):
        return raw
    return "24h"


_NODEMAVEN_API_CACHE: dict[str, tuple[str, str]] = {}


def fetch_nodemaven_api_credentials(api_key: str) -> tuple[str, str] | None:
    key = (api_key or "").strip()
    if not key:
        return None
    if key in _NODEMAVEN_API_CACHE:
        return _NODEMAVEN_API_CACHE[key]
    try:
        import httpx

        headers = {"Authorization": f"x-api-key {key}", "Accept": "application/json"}
        with httpx.Client(timeout=10.0) as client:
            resp = client.get("https://api.nodemaven.com/api/v2/base/sub-users/", headers=headers)
            if resp.status_code == 200:
                payload = resp.json()
                items = []
                if isinstance(payload, dict):
                    items = payload.get("payload") or payload.get("results") or []
                elif isinstance(payload, list):
                    items = payload
                if isinstance(items, list):
                    sorted_items = sorted(
                        (i for i in items if isinstance(i, dict)),
                        key=lambda x: 0 if x.get("is_default_user") else 1,
                    )
                    for item in sorted_items:
                        u = str(item.get("proxy_username") or item.get("username") or "").strip()
                        p = str(item.get("proxy_password") or item.get("password") or "").strip()
                        if u and p:
                            _NODEMAVEN_API_CACHE[key] = (u, p)
                            return (u, p)
            # Also check /account/ in case proxy credentials are returned on main account
            acc_resp = client.get("https://api.nodemaven.com/api/v2/base/account/", headers=headers)
            if acc_resp.status_code == 200:
                acc_data = acc_resp.json()
                if isinstance(acc_data, dict):
                    u = str(acc_data.get("proxy_username") or acc_data.get("username") or "").strip()
                    p = str(acc_data.get("proxy_password") or acc_data.get("password") or "").strip()
                    if u and p:
                        _NODEMAVEN_API_CACHE[key] = (u, p)
                        return (u, p)
    except Exception:
        pass
    return None


def fetch_nodemaven_balance(api_key: str) -> dict | None:
    key = (api_key or "").strip()
    if not key:
        return None
    try:
        import httpx

        headers = {"Authorization": f"x-api-key {key}", "Accept": "application/json"}
        with httpx.Client(timeout=8.0) as client:
            resp = client.get("https://api.nodemaven.com/api/v2/base/account/balance/", headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return None


def resolve_nodemaven_config(conn=None) -> dict | None:
    api_key = os.getenv("NODEMAVEN_API_KEY", "").strip()
    user = os.getenv("NODEMAVEN_USER", "").strip()
    password = os.getenv("NODEMAVEN_PASS", "").strip() or os.getenv("NODEMAVEN_PASSWORD", "").strip()
    host = os.getenv("NODEMAVEN_HOST", "").strip()
    port = os.getenv("NODEMAVEN_PORT", "").strip()
    ttl = os.getenv("NODEMAVEN_TTL", "").strip()
    flt = os.getenv("NODEMAVEN_FILTER", "").strip()
    default_country = os.getenv("NODEMAVEN_DEFAULT_COUNTRY", "").strip()

    def _read_kv(c) -> None:
        nonlocal api_key, user, password, host, port, ttl, flt, default_country
        try:
            rows = dict(
                c.execute(
                    """
                    SELECT key, value FROM kv_settings
                    WHERE key IN (
                        'nodemaven_api_key', 'nodemaven_user', 'nodemaven_pass',
                        'nodemaven_host', 'nodemaven_port', 'nodemaven_ttl',
                        'nodemaven_filter', 'nodemaven_default_country'
                    )
                    """
                ).fetchall()
            )
            api_key = api_key or str(rows.get("nodemaven_api_key") or "").strip()
            user = user or str(rows.get("nodemaven_user") or "").strip()
            password = password or str(rows.get("nodemaven_pass") or "").strip()
            host = host or str(rows.get("nodemaven_host") or "").strip()
            port = port or str(rows.get("nodemaven_port") or "").strip()
            ttl = ttl or str(rows.get("nodemaven_ttl") or "").strip()
            flt = flt or str(rows.get("nodemaven_filter") or "").strip()
            default_country = default_country or str(rows.get("nodemaven_default_country") or "").strip()
        except Exception:
            pass

    if conn is not None:
        _read_kv(conn)
    elif (not user or not password) and _should_use_global_db_fallback():
        try:
            with contextlib.closing(sqlite3.connect(DEFAULT_DB, timeout=15.0)) as c:
                _read_kv(c)
        except Exception:
            pass

    if (not user or not password) and api_key:
        fetched = fetch_nodemaven_api_credentials(api_key)
        if fetched:
            user, password = fetched
            if conn is not None:
                try:
                    now = utc_now()
                    for k, v in (("nodemaven_user", user), ("nodemaven_pass", password)):
                        conn.execute(
                            """
                            INSERT INTO kv_settings (key, value, updated_at)
                            VALUES (?, ?, ?)
                            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                            """,
                            (k, v, now),
                        )
                    conn.commit()
                except Exception:
                    pass

    if not user or not password:
        return None

    try:
        port_int = int(port or 1080)
    except (TypeError, ValueError):
        port_int = 1080
    ttl_str = _normalize_nodemaven_ttl(ttl)

    return {
        "api_key": api_key or None,
        "user": user,
        "password": password,
        "host": host or "gate.nodemaven.com",
        "port": port_int,
        "ttl": ttl_str,
        "filter": (flt or "medium").strip().lower(),
        "default_country": (default_country or "us").strip().lower() or "us",
    }


def make_nodemaven_sid(account_key: str | int) -> str:
    raw = str(account_key or "").strip()
    if raw.endswith(".session"):
        raw = Path(raw).stem
    clean = re.sub(r"[^a-zA-Z0-9]", "", raw).lower()
    if not clean:
        clean = hashlib.sha1(str(account_key).encode("utf-8")).hexdigest()[:10]
    sid = f"foldeskacc{clean}"
    return sid[:28]


def build_nodemaven_proxy_url(
    account_key: str | int,
    phone: str | None = None,
    preset: str | None = None,
    conn=None,
) -> str | None:
    cfg = resolve_nodemaven_config(conn)
    if not cfg:
        return None
    country = infer_proxy_country(phone=phone, preset=preset, default_country=cfg["default_country"])
    sid = make_nodemaven_sid(account_key)
    base_user = cfg["user"]
    # If the user pasted a full NodeMaven login string from dashboard, normalize sid and country
    if "-sid-" in base_user:
        base_user = re.sub(r"-sid-[a-zA-Z0-9_]+", "", base_user)
    if "-country-" in base_user:
        base_user = re.sub(r"-country-[a-zA-Z]{2}", "", base_user)
    if "-ttl-" in base_user:
        base_user = re.sub(r"-ttl-[a-zA-Z0-9]+", "", base_user)
    if "-filter-" in base_user:
        base_user = re.sub(r"-filter-[a-zA-Z0-9_]+", "", base_user)
    base_user = base_user.strip("-")

    full_user = (
        f"{base_user}-country-{country}-sid-{sid}"
        f"-ttl-{cfg['ttl']}-filter-{cfg['filter']}"
    )
    return f"socks5://{full_user}:{cfg['password']}@{cfg['host']}:{cfg['port']}"


def mask_proxy_url(proxy_url: str | None) -> str | None:
    if not proxy_url:
        return None
    raw = str(proxy_url).strip()
    candidate = _normalize_raw_proxy_url(raw) if "://" not in raw else raw
    try:
        parsed = urlparse(candidate)
        if not parsed.hostname:
            return "***" if (":" in raw or "@" in raw) else raw
        auth = ""
        if parsed.username:
            auth = f"{unquote(parsed.username)}:***@" if parsed.password else f"{unquote(parsed.username)}@"
        port_part = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{auth}{parsed.hostname}{port_part}"
    except Exception:
        return "***"


def _normalize_raw_proxy_url(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    # Support raw NodeMaven generator format: host:port:username:password
    if "://" not in text and "@" not in text:
        parts = text.split(":")
        if len(parts) == 4 and parts[1].isdigit():
            host, port, user, pwd = parts
            return f"socks5://{user}:{pwd}@{host}:{port}"
    if "://" not in text:
        return f"socks5://{text}"
    return text


async def probe_proxy_ip(proxy_url: str, timeout: float = 8.0) -> dict:
    norm = _normalize_raw_proxy_url(proxy_url)
    parsed_tuple = _parse_proxy_for_telethon(norm)
    if not parsed_tuple:
        return {"ok": False, "error": "Некорректный формат прокси"}
    try:
        from python_socks.async_.asyncio import Proxy
        import json as _json

        proxy = Proxy.from_url(norm, rdns=True)
        sock = await asyncio.wait_for(
            proxy.connect(dest_host="ip-api.com", dest_port=80),
            timeout=timeout,
        )
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(sock=sock),
            timeout=timeout,
        )
        try:
            req = (
                "GET /json/?fields=status,country,countryCode,city,isp,query HTTP/1.1\r\n"
                "Host: ip-api.com\r\n"
                "User-Agent: FoldeskCRM/1.0\r\n"
                "Connection: close\r\n\r\n"
            )
            writer.write(req.encode("ascii"))
            await writer.drain()
            raw_resp = await asyncio.wait_for(reader.read(4096), timeout=timeout)
        finally:
            writer.close()
        body = raw_resp.decode("utf-8", "replace").split("\r\n\r\n", 1)[-1].strip()
        start = body.find("{")
        end = body.rfind("}")
        if start != -1 and end != -1:
            data = _json.loads(body[start : end + 1])
            return {
                "ok": data.get("status") == "success",
                "ip": data.get("query"),
                "country": data.get("country"),
                "country_code": str(data.get("countryCode") or "").lower(),
                "city": data.get("city"),
                "isp": data.get("isp"),
                "proxy_masked": mask_proxy_url(norm),
            }
        return {"ok": False, "error": "Пустой ответ от гео-сервиса", "proxy_masked": mask_proxy_url(norm)}
    except Exception as exc:
        return {
            "ok": False,
            "error": _clip_error(exc),
            "proxy_masked": mask_proxy_url(norm),
        }


def _parse_proxy_for_telethon(proxy_url: str | None) -> tuple | None:
    if not proxy_url:
        return None
    raw = _normalize_raw_proxy_url(str(proxy_url))
    if not raw:
        return None
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "socks5").lower()
    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        return None
    # PySocks constants: SOCKS4 = 1, SOCKS5 = 2, HTTP = 3
    if scheme.startswith("http"):
        proxy_type = 3
    elif scheme == "socks4":
        proxy_type = 1
    else:
        proxy_type = 2
    try:
        import socks  # type: ignore

        if scheme.startswith("http"):
            proxy_type = getattr(socks, "HTTP", 3)
        elif scheme == "socks4":
            proxy_type = getattr(socks, "SOCKS4", 1)
        else:
            proxy_type = getattr(socks, "SOCKS5", 2)
    except Exception:
        pass
    user = unquote(parsed.username) if parsed.username else None
    pwd = unquote(parsed.password) if parsed.password else None
    return (proxy_type, host, int(port), True, user, pwd)


class TelethonGateway(TelegramGateway):
    _supports_avatar_username = True

    def __init__(self):
        self._clients = {}
        self._locks = {}
        self._proxies = {}
        self._proxy_changed: set[str] = set()
        self._account_ids: dict[str, int] = {}
        self._app_credentials = {}
        self._device_profiles = {}
        self._session_strings: dict[str, str] = {}
        self._warmed_dialogs: set[str] = set()
        self._warmed_sids: dict[str, float] = {}
        self._sid_warmup_locks_by_loop: weakref.WeakKeyDictionary = (
            weakref.WeakKeyDictionary()
        )
        self._disconnect_events: dict[str, list[float]] = {}
        self._leaked_task_events: list[float] = []
        self._rpc_timeout: float = float(os.getenv("TG_RPC_TIMEOUT", "25.0") or "25.0")
        self._disconnect_timeout: float = float(
            os.getenv("TG_DISCONNECT_TIMEOUT", "5.0") or "5.0"
        )
        self._connect_retry_delay: float = float(
            os.getenv("TG_CONNECT_RETRY_DELAY", "0.25") or "0.25"
        )
        self._spambot_poll_sleep: float = float(
            os.getenv("TG_SPAMBOT_POLL_SLEEP", "0.8") or "0.8"
        )
        self._avatar_timeout: float = float(os.getenv("TG_AVATAR_TIMEOUT", "4.0") or "4.0")
        self._avatar_lock_timeout: float = float(
            os.getenv("TG_AVATAR_LOCK_TIMEOUT", "0.25") or "0.25"
        )
        self._avatar_max_concurrent: int = max(
            1, int(os.getenv("TG_AVATAR_MAX_CONCURRENT", "2") or "2")
        )
        self._avatar_error_cooldown: float = float(
            os.getenv("TG_AVATAR_ERROR_COOLDOWN", "60.0") or "60.0"
        )
        self._avatar_semaphores: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._avatar_pending_by_loop: weakref.WeakKeyDictionary = (
            weakref.WeakKeyDictionary()
        )
        self._avatar_cooldowns: dict[tuple[str, str], float] = {}
        self._avatar_last_outcomes: dict[tuple[str, str], str] = {}

    def _sid_key_from_proxy(self, proxy_url: str | None) -> str | None:
        raw = str(proxy_url or "").strip()
        if not raw:
            return None
        m = re.search(r"-sid-([a-zA-Z0-9_]+)", raw)
        if m:
            return f"sid:{m.group(1).lower()}"
        parsed = _parse_proxy_for_telethon(raw)
        if parsed:
            return f"proxy:{parsed[1]}:{parsed[2]}:{parsed[4] or ''}"
        return None

    def _sid_warmup_lock(self, sid_key: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        loop_locks = self._sid_warmup_locks_by_loop.get(loop)
        if loop_locks is None:
            loop_locks = {}
            self._sid_warmup_locks_by_loop[loop] = loop_locks
        lock = loop_locks.get(sid_key)
        if lock is None:
            lock = asyncio.Lock()
            loop_locks[sid_key] = lock
        return lock

    def _account_telemetry_key(self, account_key: int | str) -> str:
        if isinstance(account_key, int):
            return str(account_key)
        raw = str(account_key or "").strip()
        if not raw:
            return "unknown"
        if raw in self._account_ids:
            return str(self._account_ids[raw])
        stem = Path(raw).stem if raw.endswith(".session") else raw
        if stem.isdigit():
            return stem
        return raw

    def record_disconnect(
        self, account_key: int | str, reason: str = "", *, now_epoch: float | None = None
    ) -> None:
        ts = float(now_epoch) if now_epoch is not None else time.time()
        cutoff = ts - 3600.0
        key = self._account_telemetry_key(account_key)
        events = [t for t in self._disconnect_events.get(key, []) if t >= cutoff]
        events.append(ts)
        self._disconnect_events[key] = events
        logger.warning(
            "TG disconnect account=%s reason=%s disconnects_1h=%d",
            key,
            reason or "unknown",
            len(events),
        )

    def _record_leaked_tasks(self, count: int, *, now_epoch: float | None = None) -> None:
        if count <= 0:
            return
        ts = float(now_epoch) if now_epoch is not None else time.time()
        cutoff = ts - 3600.0
        self._leaked_task_events = [t for t in self._leaked_task_events if t >= cutoff]
        self._leaked_task_events.extend([ts] * int(count))

    def get_telemetry(self, *, now_epoch: float | None = None) -> dict:
        ts = float(now_epoch) if now_epoch is not None else time.time()
        cutoff = ts - 3600.0
        by_acc: dict[str, int] = {}
        for k, timestamps in list(self._disconnect_events.items()):
            recent = [t for t in timestamps if t >= cutoff]
            if recent:
                self._disconnect_events[k] = recent
                by_acc[k] = len(recent)
            else:
                self._disconnect_events.pop(k, None)
        self._leaked_task_events = [t for t in self._leaked_task_events if t >= cutoff]
        connected_clients = 0
        for client in list(self._clients.values()):
            try:
                if callable(getattr(client, "is_connected", None)) and client.is_connected():
                    connected_clients += 1
            except Exception:
                pass
        return {
            "disconnects_1h_by_account": by_acc,
            "disconnects_1h_total": sum(by_acc.values()),
            "leaked_tasks_1h": len(self._leaked_task_events),
            "connected_clients": connected_clients,
        }

    def invalidate_proxy(self, key: str | int | None) -> None:
        if key is None:
            return
        old = self._proxies.pop(key, None)
        sid_key = self._sid_key_from_proxy(old)
        if sid_key:
            self._warmed_sids.pop(sid_key, None)
        key_str = str(key).strip()
        if not key_str:
            return
        old_str = self._proxies.pop(key_str, None)
        sid_key2 = self._sid_key_from_proxy(old_str)
        if sid_key2:
            self._warmed_sids.pop(sid_key2, None)
        if isinstance(key, int) or key_str.isdigit():
            stems = {key_str, f"acc{key_str}", f"acc_{key_str}"}
            for k in list(self._proxies.keys()):
                if Path(str(k)).stem in stems:
                    popped = self._proxies.pop(k, None)
                    sk = self._sid_key_from_proxy(popped)
                    if sk:
                        self._warmed_sids.pop(sk, None)

    def set_session_string(self, session_path: str, session_string: str | None) -> None:
        if not session_path:
            return
        clean = (session_string or "").strip() or None
        if clean:
            self._session_strings[session_path] = clean
        else:
            self._session_strings.pop(session_path, None)

    def get_session_string(self, session_path: str) -> str | None:
        if not session_path:
            return None
        return self._session_strings.get(session_path)

    def clear_session(self, session_path: str) -> None:
        if not session_path:
            return
        self._session_strings.pop(session_path, None)
        self._warmed_dialogs.discard(session_path)
        self._proxy_changed.discard(session_path)

    def _resolve_session_string(self, session_path: str) -> str | None:
        if not session_path:
            return None
        cached = self._session_strings.get(session_path)
        if cached:
            return cached
        if _should_use_global_db_fallback(session_path):
            try:
                with contextlib.closing(sqlite3.connect(DEFAULT_DB, timeout=15.0)) as conn:
                    row = conn.execute(
                        "SELECT session_string FROM accounts WHERE session_path = ? ORDER BY id DESC LIMIT 1",
                        (session_path,),
                    ).fetchone()
                    if row and row[0] and str(row[0]).strip():
                        val = str(row[0]).strip()
                        try:
                            from telethon.sessions import StringSession

                            parsed_ss = StringSession(val)
                            ak = getattr(parsed_ss, "auth_key", None)
                            key = getattr(ak, "key", None) if ak is not None else None
                            if key and len(bytes(key)) == 256:
                                self._session_strings[session_path] = val
                                return val
                        except Exception:
                            pass
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "no such table" not in msg and "no such column" not in msg:
                    raise GatewayError("БД временно заблокирована при чтении сессии") from exc
            except Exception:
                pass
        extracted = extract_string_session_from_sqlite(resolve_session(session_path))
        if extracted:
            self._session_strings[session_path] = extracted
            if _should_use_global_db_fallback(session_path):
                try:
                    with contextlib.closing(sqlite3.connect(DEFAULT_DB, timeout=15.0)) as conn:
                        with conn:
                            conn.execute(
                                "UPDATE accounts SET session_string = ? WHERE session_path = ? AND (session_string IS NULL OR session_string = '')",
                                (extracted, session_path),
                            )
                except Exception:
                    pass
            return extracted
        return None

    def set_proxy(self, session_path: str, proxy_url: str | None) -> None:
        if not session_path:
            return
        clean = (proxy_url or "").strip() or None
        old_proxy = self._proxies.get(session_path)
        if clean:
            self._proxies[session_path] = clean
        else:
            self._proxies.pop(session_path, None)
        if clean != old_proxy:
            old_sid = self._sid_key_from_proxy(old_proxy)
            if old_sid:
                self._warmed_sids.pop(old_sid, None)
            if session_path in self._clients:
                self._proxy_changed.add(session_path)

    async def apply_proxy(self, session_path: str, proxy_url: str | None) -> None:
        """Safely swap proxy under per-session lock, awaiting full disconnect of any existing client."""
        if not session_path:
            return
        async with self._session_lock(session_path):
            clean = (proxy_url or "").strip() or None
            old_proxy = self._proxies.get(session_path)
            if clean:
                self._proxies[session_path] = clean
            else:
                self._proxies.pop(session_path, None)
            self._proxy_changed.discard(session_path)
            if clean != old_proxy:
                old_sid = self._sid_key_from_proxy(old_proxy)
                if old_sid:
                    self._warmed_sids.pop(old_sid, None)
                old_client = self._clients.pop(session_path, None)
                self._warmed_dialogs.discard(session_path)
                if old_client is not None:
                    await self._safe_disconnect(old_client)
                    self.record_disconnect(session_path, reason="proxy_changed")

    def set_app_credentials(
        self, session_path: str, app_id: int | str | None, app_hash: str | None
    ) -> None:
        if not session_path or not app_id or not app_hash:
            return
        try:
            self._app_credentials[session_path] = (int(app_id), str(app_hash).strip())
        except (TypeError, ValueError):
            pass

    def set_device_profile(
        self,
        session_path: str,
        *,
        device_model: str | None = None,
        system_version: str | None = None,
        app_version: str | None = None,
        lang_code: str | None = None,
        system_lang_code: str | None = None,
    ) -> None:
        if not session_path:
            return
        prof = {
            k: v
            for k, v in {
                "device_model": (device_model or "").strip() or None,
                "system_version": (system_version or "").strip() or None,
                "app_version": (app_version or "").strip() or None,
                "lang_code": (lang_code or "").strip() or None,
                "system_lang_code": (system_lang_code or "").strip() or None,
            }.items()
            if v is not None
        }
        if prof:
            self._device_profiles[session_path] = prof

    def _resolve_device_profile(self, session_path: str | None = None) -> dict[str, str]:
        acc_id_hint: int | None = None
        if session_path:
            acc_id_hint = self._account_ids.get(session_path)
            if acc_id_hint is None:
                stem = Path(session_path).stem
                if stem.isdigit():
                    acc_id_hint = int(stem)
        defaults = deterministic_device_profile(acc_id_hint)
        if not session_path:
            return defaults
        cached = self._device_profiles.get(session_path)
        if cached:
            return {**defaults, **cached}
        if _should_use_global_db_fallback(session_path):
            try:
                with contextlib.closing(sqlite3.connect(DEFAULT_DB, timeout=15.0)) as c:
                    row = c.execute(
                        """
                        SELECT id, device_model, system_version, app_version, lang_code, system_lang_code
                        FROM accounts
                        WHERE session_path = ?
                        ORDER BY id DESC LIMIT 1
                        """,
                        (session_path,),
                    ).fetchone()
                    if row:
                        if row[0] is not None:
                            self._account_ids[session_path] = int(row[0])
                            defaults = deterministic_device_profile(int(row[0]))
                        db_prof = {
                            k: str(v).strip()
                            for k, v in zip(
                                ("device_model", "system_version", "app_version", "lang_code", "system_lang_code"),
                                row[1:],
                            )
                            if v and str(v).strip()
                        }
                        if db_prof:
                            self._device_profiles[session_path] = db_prof
                            return {**defaults, **db_prof}
            except Exception:
                pass
        return defaults

    def _resolve_proxy(self, session_path: str, conn=None) -> str | None:
        cached = self._proxies.get(session_path)
        if cached and _parse_proxy_for_telethon(cached) is not None:
            return cached

        acc_id: int | None = self._account_ids.get(session_path)
        phone: str | None = None
        db_proxy = cached
        if conn is not None:
            try:
                row = conn.execute(
                    "SELECT id, phone, proxy_url FROM accounts WHERE session_path = ? ORDER BY id DESC LIMIT 1",
                    (session_path,),
                ).fetchone()
                if row:
                    acc_id = int(row[0])
                    self._account_ids[session_path] = acc_id
                    phone = row[1]
                    db_proxy = db_proxy or row[2]
            except Exception as exc:
                raise GatewayError(
                    f"Ошибка чтения конфигурации прокси из БД для {session_path}: {exc}"
                ) from exc
        elif _should_use_global_db_fallback(session_path):
            try:
                with contextlib.closing(sqlite3.connect(DEFAULT_DB, timeout=15.0)) as c:
                    row = c.execute(
                        "SELECT id, phone, proxy_url FROM accounts WHERE session_path = ? ORDER BY id DESC LIMIT 1",
                        (session_path,),
                    ).fetchone()
                    if row:
                        acc_id = int(row[0])
                        self._account_ids[session_path] = acc_id
                        phone = row[1]
                        db_proxy = db_proxy or row[2]
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise GatewayError(
                        f"БД недоступна при чтении прокси для {session_path}: {exc}"
                    ) from exc
            except Exception as exc:
                raise GatewayError(
                    f"Ошибка чтения конфигурации прокси из БД для {session_path}: {exc}"
                ) from exc

        proxy_val = str(db_proxy or "").strip()
        if proxy_val.lower() in ("direct", "none", "off"):
            return None
        if proxy_val and _parse_proxy_for_telethon(proxy_val) is not None:
            self._proxies[session_path] = proxy_val
            return proxy_val

        nm_cfg = resolve_nodemaven_config(conn)
        proxy_required = bool(nm_cfg) or bool(proxy_val)
        if not proxy_required:
            return None

        if acc_id is None:
            raise GatewayError(
                f"Не удалось определить account_id для стабильного прокси ({session_path}); прямое подключение заблокировано"
            )

        nm_url = build_nodemaven_proxy_url(
            account_key=int(acc_id),
            phone=phone,
            preset=proxy_val or "auto",
            conn=conn,
        )
        if not nm_url:
            raise GatewayError(
                f"Прокси '{proxy_val or 'auto'}' для аккаунта #{acc_id} не разрешился; откат на прямой VPS IP заблокирован"
            )
        self._proxies[session_path] = nm_url
        return nm_url

    def _session_lock(self, session_path: str) -> asyncio.Lock:
        lock = self._locks.get(session_path)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_path] = lock
        return lock

    def _credentials(self, session_path: str | None = None):
        if session_path and session_path in self._app_credentials:
            return self._app_credentials[session_path]
        if session_path and _should_use_global_db_fallback(session_path):
            try:
                with contextlib.closing(sqlite3.connect(DEFAULT_DB, timeout=15.0)) as conn:
                    acc_row = conn.execute(
                        "SELECT api_id, api_hash FROM accounts WHERE session_path = ? ORDER BY id DESC LIMIT 1",
                        (session_path,),
                    ).fetchone()
                    if acc_row and acc_row[0] and acc_row[1]:
                        creds = (int(acc_row[0]), str(acc_row[1]).strip())
                        self._app_credentials[session_path] = creds
                        return creds
            except Exception:
                pass
        api_id = os.getenv("TG_API_ID", "").strip()
        api_hash = os.getenv("TG_API_HASH", "").strip()
        if not api_id or not api_hash:
            if _should_use_global_db_fallback(session_path):
                try:
                    with contextlib.closing(sqlite3.connect(DEFAULT_DB, timeout=15.0)) as conn:
                        rows = dict(
                            conn.execute(
                                "SELECT key, value FROM kv_settings WHERE key IN ('tg_api_id', 'tg_api_hash')"
                            ).fetchall()
                        )
                        api_id = api_id or str(rows.get("tg_api_id") or "").strip()
                        api_hash = api_hash or str(rows.get("tg_api_hash") or "").strip()
                except Exception:
                    pass
            if (not api_id or not api_hash) and os.environ.get("TG_REQUIRE_EXPLICIT_API_CREDS") != "1":
                api_id = "2040"
                api_hash = "b18441a1ff607e10a989891a5462e627"
        if not api_id or not api_hash:
            raise GatewayError(
                "Нужны ключи TG_API_ID и TG_API_HASH с https://my.telegram.org/apps"
            )
        return int(api_id), api_hash

    async def _safe_disconnect(self, client) -> None:
        if client is None:
            return
        try:
            is_conn_fn = getattr(client, "is_connected", None)
            has_sender = getattr(client, "_sender", None) is not None
            has_borrowed = bool(getattr(client, "_borrowed_senders", None))
            should_disc = (
                True
                if not callable(is_conn_fn)
                else bool(is_conn_fn() or has_sender or has_borrowed)
            )
            if should_disc and hasattr(client, "disconnect"):
                disc_res = client.disconnect()
                if inspect.isawaitable(disc_res):
                    await asyncio.wait_for(disc_res, timeout=self._disconnect_timeout)
        except (asyncio.TimeoutError, Exception):
            pass

        # Reap every lingering Telethon sender/connection/borrowed task to eliminate
        # "Task was destroyed but it is pending!" leaks (Telethon 1.45 Connection.disconnect bug).
        lingering: list[asyncio.Task] = []
        seen_task_ids: set[int] = set()

        def _collect_task(task_obj) -> None:
            if isinstance(task_obj, asyncio.Task) and not task_obj.done():
                tid = id(task_obj)
                if tid not in seen_task_ids:
                    seen_task_ids.add(tid)
                    lingering.append(task_obj)

        for attr_name in ("_updates_handle", "_keepalive_handle", "_ping_task"):
            _collect_task(getattr(client, attr_name, None))

        senders: list = []
        main_sender = getattr(client, "_sender", None)
        if main_sender is not None:
            senders.append(main_sender)
        borrowed = getattr(client, "_borrowed_senders", None)
        if isinstance(borrowed, dict):
            for entry in list(borrowed.values()):
                if isinstance(entry, tuple):
                    for part in entry:
                        if part is not None and (
                            hasattr(part, "_connection")
                            or hasattr(part, "_send_loop_handle")
                            or hasattr(part, "disconnect")
                        ):
                            senders.append(part)
                elif entry is not None:
                    senders.append(entry)
            borrowed.clear()
        elif isinstance(borrowed, (list, set, tuple)):
            for entry in list(borrowed):
                if entry is not None:
                    senders.append(entry)

        for sender in senders:
            for attr_name in (
                "_send_loop_handle",
                "_recv_loop_handle",
                "_reconnect_task",
                "_ack_handle",
                "_send_queue_task",
            ):
                _collect_task(getattr(sender, attr_name, None))
            conn_obj = getattr(sender, "_connection", None)
            if conn_obj is not None:
                for conn_attr in ("_send_task", "_recv_task"):
                    _collect_task(getattr(conn_obj, conn_attr, None))
                writer = getattr(conn_obj, "_writer", None)
                if writer is not None and hasattr(writer, "close"):
                    try:
                        writer.close()
                    except Exception:
                        pass

        if lingering:
            self._record_leaked_tasks(len(lingering))
            for task_obj in lingering:
                try:
                    task_obj.cancel()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(
                    asyncio.gather(*lingering, return_exceptions=True),
                    timeout=1.0,
                )
            except (asyncio.TimeoutError, Exception):
                pass
        try:
            sess = getattr(client, "session", None)
            if sess is not None and hasattr(sess, "close"):
                sess.close()
        except Exception:
            pass

    async def _drop_zombie_client_unlocked(self, session_path: str) -> None:
        client = self._clients.pop(session_path, None)
        self._warmed_dialogs.discard(session_path)
        self._proxy_changed.discard(session_path)
        self.invalidate_proxy(session_path)
        if client is not None:
            self.record_disconnect(session_path, reason="zombie_drop")
        await self._safe_disconnect(client)

    async def _ensure_connected(self, session_path: str):
        if session_path in self._proxy_changed:
            self._proxy_changed.discard(session_path)
            old_client = self._clients.pop(session_path, None)
            self._warmed_dialogs.discard(session_path)
            if old_client is not None:
                await self._safe_disconnect(old_client)
                self.record_disconnect(session_path, reason="proxy_changed")

        client = self._clients.get(session_path)
        if client is not None:
            if client.is_connected():
                return client, False
            try:
                await asyncio.wait_for(client.connect(), timeout=self._rpc_timeout)
                return client, False
            except BaseException as exc:
                await self._safe_disconnect(client)
                self._clients.pop(session_path, None)
                self._warmed_dialogs.discard(session_path)
                if isinstance(exc, Exception):
                    self.record_disconnect(session_path, reason="reconnect_failed")
                else:
                    raise
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        api_id, api_hash = self._credentials(session_path)
        primary_url = self._resolve_proxy(session_path)
        dev_profile = self._resolve_device_profile(session_path)
        sess_str = self._resolve_session_string(session_path)
        proxy_tuple = _parse_proxy_for_telethon(primary_url)
        sid_key = self._sid_key_from_proxy(primary_url)
        proxy_mode = classify_proxy_mode(
            primary_url, nodemaven_configured=bool(primary_url and "nodemaven.com" in primary_url.lower())
        )
        last_exc: Exception | None = None

        async def _connect_once(cl) -> None:
            if sid_key and sid_key not in self._warmed_sids:
                async with self._sid_warmup_lock(sid_key):
                    await asyncio.wait_for(cl.connect(), timeout=self._rpc_timeout)
                    self._warmed_sids[sid_key] = time.monotonic()
            else:
                await asyncio.wait_for(cl.connect(), timeout=self._rpc_timeout)

        for attempt in range(2):
            if sess_str:
                try:
                    session_obj = StringSession(sess_str)
                except Exception:
                    session_obj = StringSession()
            else:
                session_obj = StringSession()
            kwargs: dict = {
                **dev_profile,
                "use_ipv6": False,
                "sequential_updates": True,
                "timeout": 15,
            }
            if proxy_tuple:
                kwargs["proxy"] = proxy_tuple
                kwargs["connection_retries"] = 1
                kwargs["retry_delay"] = 1
            client = TelegramClient(session_obj, api_id, api_hash, **kwargs)
            try:
                await _connect_once(client)
                self._clients[session_path] = client
                logger.info(
                    "TG connected account=%s session=%s proxy_mode=%s",
                    self._account_telemetry_key(session_path),
                    session_path,
                    proxy_mode,
                )
                return client, False
            except BaseException as exc:
                await self._safe_disconnect(client)
                if not isinstance(exc, Exception):
                    raise
                if sid_key:
                    self._warmed_sids.pop(sid_key, None)
                last_exc = exc
                if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                    break
                if attempt == 0:
                    await asyncio.sleep(self._connect_retry_delay)

        if last_exc is not None:
            if _classify_session_error(last_exc).get("health") not in (
                "unauthorized",
                "banned",
                "frozen",
            ):
                self.invalidate_proxy(session_path)
            raise last_exc
        raise GatewayError("Не удалось подключиться к Telegram")

    async def _open(self, session_path: str):
        return await self._ensure_connected(session_path)

    async def _close(self, session_path: str) -> None:
        async with self._session_lock(session_path):
            client = self._clients.pop(session_path, None)
            self._proxy_changed.discard(session_path)
            self.invalidate_proxy(session_path)
            self._app_credentials.pop(session_path, None)
            self._device_profiles.pop(session_path, None)
            self._warmed_dialogs.discard(session_path)
            await self._safe_disconnect(client)

    async def close_all(self) -> None:
        for path in list(self._clients.keys()):
            try:
                await self._close(path)
            except Exception:
                pass
        self._proxy_changed.clear()

    def _reset_corrupted_session_file(self, session_path: str) -> None:
        try:
            abs_p = resolve_session(session_path)
            if abs_p.exists() and abs_p.is_file():
                backup_p = abs_p.parent / f"backup_{abs_p.name}"
                shutil.move(str(abs_p), str(backup_p))
            for suffix in ("-journal", "-wal", "-shm"):
                sidecar = abs_p.with_name(abs_p.name + suffix)
                if sidecar.exists():
                    sidecar.unlink()
        except Exception:
            pass

    async def request_code(self, phone: str, session_path: str) -> str:
        from telethon.sessions import StringSession

        async with self._session_lock(session_path):
            for attempt in range(2):
                try:
                    client, _owned = await self._open(session_path)
                    sent = await client.send_code_request(phone)
                    sess = getattr(client, "session", None)
                    if sess is not None and getattr(sess, "auth_key", None):
                        try:
                            interm = StringSession.save(sess) or None
                        except Exception:
                            interm = None
                        if interm:
                            self._session_strings[session_path] = interm
                    return sent.phone_code_hash
                except GatewayError:
                    raise
                except Exception as exc:
                    await self._close(session_path)
                    if attempt == 0 and _classify_session_error(exc).get("health") == "unauthorized":
                        self.clear_session(session_path)
                        self._reset_corrupted_session_file(session_path)
                        continue
                    raise GatewayError(str(exc) or "Не удалось отправить код") from exc

    async def confirm_code(
        self, phone: str, code: str, phone_code_hash: str, session_path: str
    ) -> dict:
        from telethon import errors
        from telethon.sessions import StringSession

        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                user = await client.sign_in(
                    phone=phone, code=code, phone_code_hash=phone_code_hash
                )
                saved_str = None
                sess = getattr(client, "session", None)
                if sess is not None and getattr(sess, "auth_key", None):
                    try:
                        saved_str = StringSession.save(sess) or None
                    except Exception:
                        saved_str = None
                if saved_str:
                    self._session_strings[session_path] = saved_str
                return {
                    "status": "connected",
                    "telegram_user_id": user.id,
                    "telegram_username": getattr(user, "username", None),
                    "telegram_name": _person_name(user),
                    "session_string": saved_str,
                }
            except errors.SessionPasswordNeededError:
                interm = None
                sess = getattr(client, "session", None)
                if sess is not None and getattr(sess, "auth_key", None):
                    try:
                        interm = StringSession.save(sess) or None
                    except Exception:
                        interm = None
                if interm:
                    self._session_strings[session_path] = interm
                    return {"status": "pending_password", "session_string": interm}
                return {"status": "pending_password"}
            except errors.PhoneCodeInvalidError as exc:
                raise GatewayError("Неверный код") from exc
            except errors.PhoneCodeExpiredError as exc:
                raise GatewayError("Код истёк, запросите новый") from exc
            except GatewayError:
                raise
            except Exception as exc:
                raise GatewayError(str(exc) or "Не удалось подтвердить код") from exc
            finally:
                if owned:
                    await self._close(session_path)

    async def confirm_password(self, password: str, session_path: str) -> dict:
        from telethon import errors
        from telethon.sessions import StringSession

        async with self._session_lock(session_path):
            owned = False
            try:
                client, owned = await self._open(session_path)
                user = await client.sign_in(password=password)
                saved_str = None
                sess = getattr(client, "session", None)
                if sess is not None and getattr(sess, "auth_key", None):
                    try:
                        saved_str = StringSession.save(sess) or None
                    except Exception:
                        saved_str = None
                if saved_str:
                    self._session_strings[session_path] = saved_str
                return {
                    "status": "connected",
                    "telegram_user_id": user.id,
                    "telegram_username": getattr(user, "username", None),
                    "telegram_name": _person_name(user),
                    "session_string": saved_str,
                }
            except errors.PasswordHashInvalidError as exc:
                raise GatewayError("Неверный пароль") from exc
            except GatewayError:
                raise
            except Exception as exc:
                raise GatewayError(str(exc) or "Не удалось подтвердить пароль") from exc
            finally:
                if owned:
                    await self._close(session_path)

    async def _evict_client_unlocked(self, session_path: str) -> None:
        client = self._clients.pop(session_path, None)
        self._warmed_dialogs.discard(session_path)
        self._session_strings.pop(session_path, None)
        await self._safe_disconnect(client)

    async def session_health(self, session_path: str) -> dict:
        async with self._session_lock(session_path):
            for attempt in range(2):
                was_cached = (
                    session_path in self._clients
                    and self._clients[session_path].is_connected()
                )
                try:
                    client, owned = await self._open(session_path)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return _classify_session_error(exc)
                try:
                    authed = await asyncio.wait_for(
                        client.is_user_authorized(), timeout=self._rpc_timeout
                    )
                    if not authed:
                        await self._evict_client_unlocked(session_path)
                        return {"health": "unauthorized", "last_error": "Сессия не авторизована"}
                    me = await asyncio.wait_for(
                        client.get_me(), timeout=self._rpc_timeout
                    )
                    if me is None:
                        await self._evict_client_unlocked(session_path)
                        return {"health": "unauthorized", "last_error": "Сессия не авторизована"}
                    return {"health": "active", "last_error": None}
                except asyncio.CancelledError:
                    raise
                except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                    await self._drop_zombie_client_unlocked(session_path)
                    if was_cached and attempt == 0:
                        continue
                    return _classify_session_error(exc)
                except Exception as exc:
                    classified = _classify_session_error(exc)
                    if classified.get("health") in ("unauthorized", "banned", "frozen"):
                        await self._evict_client_unlocked(session_path)
                    return classified
                finally:
                    if owned:
                        try:
                            await self._close(session_path)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            pass
            return {"health": "offline", "last_error": "Нет связи"}

    async def probe_spambot(
        self, session_path: str, *, now_utc: datetime | None = None
    ) -> dict:
        async with self._session_lock(session_path):
            try:
                client, owned = await self._open(session_path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return {
                    "ok": False,
                    "limited": None,
                    "limited_until_utc": None,
                    "is_expired_limit": False,
                    "expired_limit_cleared": False,
                    "reply_text": _clip_error(exc),
                }

            async def _send_start_and_read(min_prev_id: int = 0) -> tuple[str, int, int]:
                sent_msg = await asyncio.wait_for(
                    client.send_message("SpamBot", "/start"), timeout=self._rpc_timeout
                )
                sent_id = int(getattr(sent_msg, "id", 0) or 0)
                floor_id = max(sent_id, int(min_prev_id or 0))
                text_found = ""
                found_id = 0
                for _ in range(6):
                    await asyncio.sleep(max(0.0, float(self._spambot_poll_sleep)))
                    msgs = await asyncio.wait_for(
                        client.get_messages("SpamBot", limit=4), timeout=self._rpc_timeout
                    )
                    for m in msgs or []:
                        if getattr(m, "out", False):
                            continue
                        mid = int(getattr(m, "id", 0) or 0)
                        txt = str(getattr(m, "message", None) or "").strip()
                        if txt and (mid > floor_id if floor_id > 0 else sent_id == 0):
                            text_found = txt
                            found_id = mid
                            break
                    if text_found:
                        break
                return text_found, sent_id, found_id

            try:
                reply_text, sent1_id, reply1_id = await _send_start_and_read(0)
                d1 = parse_spambot_details(reply_text, now_utc=now_utc)
                if d1["is_expired_limit"]:
                    try:
                        reply2, _sent2_id, _reply2_id = await _send_start_and_read(
                            max(sent1_id, reply1_id, 1)
                        )
                    except asyncio.CancelledError:
                        raise
                    except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                        await self._drop_zombie_client_unlocked(session_path)
                        return {
                            "ok": False,
                            "limited": True,
                            "expired_limit_cleared": False,
                            "limited_until_utc": d1["limited_until_utc"],
                            "is_expired_limit": False,
                            "reply_text": _clip_error(exc) or reply_text,
                        }
                    except Exception as exc:
                        return {
                            "ok": False,
                            "limited": True,
                            "expired_limit_cleared": False,
                            "limited_until_utc": d1["limited_until_utc"],
                            "is_expired_limit": False,
                            "reply_text": _clip_error(exc) or reply_text,
                        }
                    d2 = parse_spambot_details(reply2, now_utc=now_utc)
                    if d2["limited"] is None:
                        return {
                            "ok": False,
                            "limited": True,
                            "expired_limit_cleared": False,
                            "limited_until_utc": d1["limited_until_utc"],
                            "is_expired_limit": False,
                            "reply_text": reply2 or reply_text,
                        }
                    if d2["limited"] is True:
                        return {
                            "ok": True,
                            "limited": True,
                            "expired_limit_cleared": False,
                            "limited_until_utc": d2["limited_until_utc"],
                            "is_expired_limit": False,
                            "reply_text": reply2,
                        }
                    return {
                        "ok": True,
                        "limited": False,
                        "expired_limit_cleared": True,
                        "limited_until_utc": d2["limited_until_utc"] or d1["limited_until_utc"],
                        "is_expired_limit": True,
                        "reply_text": reply2,
                    }
                return {
                    "ok": bool(reply_text),
                    "limited": d1["limited"],
                    "expired_limit_cleared": False,
                    "limited_until_utc": d1["limited_until_utc"],
                    "is_expired_limit": False,
                    "reply_text": reply_text,
                }
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                await self._drop_zombie_client_unlocked(session_path)
                return {
                    "ok": False,
                    "limited": None,
                    "limited_until_utc": None,
                    "is_expired_limit": False,
                    "expired_limit_cleared": False,
                    "reply_text": _clip_error(exc),
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "limited": None,
                    "limited_until_utc": None,
                    "is_expired_limit": False,
                    "expired_limit_cleared": False,
                    "reply_text": _clip_error(exc),
                }
            finally:
                if owned:
                    try:
                        await self._close(session_path)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass

    async def search_dialogs(self, session_path: str, query: str, limit: int = 30) -> list:
        async with self._session_lock(session_path):
            for attempt in range(2):
                was_cached = (
                    session_path in self._clients
                    and self._clients[session_path].is_connected()
                )
                client, owned = await self._open(session_path)
                try:
                    return await asyncio.wait_for(
                        self._search(client, query, limit), timeout=self._rpc_timeout
                    )
                except GatewayError:
                    raise
                except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                    await self._drop_zombie_client_unlocked(session_path)
                    if was_cached and attempt == 0:
                        continue
                    raise GatewayError(str(exc) or "Таймаут чтения диалогов") from exc
                except Exception as exc:
                    if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                        await self._evict_client_unlocked(session_path)
                    raise GatewayError(str(exc) or "Не удалось прочитать диалоги") from exc
                finally:
                    if owned:
                        await self._close(session_path)
            raise GatewayError("Не удалось прочитать диалоги")

    async def load_inbox(self, session_path: str, limit: int = 30) -> list:
        async with self._session_lock(session_path):
            for attempt in range(2):
                was_cached = (
                    session_path in self._clients
                    and self._clients[session_path].is_connected()
                )
                client, owned = await self._open(session_path)
                try:
                    return await asyncio.wait_for(
                        self._load_private(client, limit), timeout=self._rpc_timeout
                    )
                except GatewayError:
                    raise
                except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                    await self._drop_zombie_client_unlocked(session_path)
                    if was_cached and attempt == 0:
                        continue
                    raise GatewayError(str(exc) or "Таймаут чтения входящих") from exc
                except Exception as exc:
                    if _classify_session_error(exc).get("health") in ("unauthorized", "banned"):
                        await self._evict_client_unlocked(session_path)
                    raise GatewayError(str(exc) or "Не удалось прочитать входящие") from exc
                finally:
                    if owned:
                        await self._close(session_path)
            raise GatewayError("Не удалось прочитать входящие")

    async def _load_private(self, client, limit: int) -> list:
        from telethon.tl.types import User

        cap = _inbox_limit(limit)
        found = []
        async for dialog in client.iter_dialogs():
            if not getattr(dialog, "is_user", False):
                continue
            if getattr(dialog, "is_group", False) or getattr(dialog, "is_channel", False):
                continue
            entity = getattr(dialog, "entity", None)
            if not isinstance(entity, User):
                continue
            ent_id = int(getattr(entity, "id", 0) or 0)
            ent_user = str(getattr(entity, "username", "") or "").strip()
            if _is_blocked_private_peer(
                ent_id,
                ent_user,
                is_self=bool(getattr(entity, "is_self", False)),
                is_bot=bool(getattr(entity, "bot", False)),
            ):
                continue
            message = getattr(dialog, "message", None)
            preview = None
            sent_at = None
            last_from = None
            if message is not None:
                text = getattr(message, "message", None)
                preview = "" if text is None else str(text)[:120]
                media_info = _extract_message_media(message)
                if not preview.strip() and media_info.get("media_type"):
                    mt = str(media_info.get("media_type") or "").strip().lower()
                    if mt == "voice":
                        preview = "[Голосовое сообщение]"
                    elif mt == "video_note":
                        preview = "[Видеосообщение]"
                    elif mt == "photo":
                        preview = "[Фото]"
                    elif mt == "video":
                        preview = "[Видео]"
                    elif mt == "audio":
                        preview = "[Аудио]"
                    elif mt == "sticker":
                        preview = "[Стикер]"
                    elif mt in ("gif", "animation"):
                        preview = "[GIF]"
                    else:
                        fname = str(media_info.get("media_filename") or "").strip()
                        preview = f"[Файл: {fname}]"[:120] if fname else "[Документ]"
                sent_at = _stamp(getattr(message, "date", None))
                last_from = 0 if getattr(message, "out", False) else 1
            raw_dlg = getattr(dialog, "dialog", None)
            raw_unread = getattr(dialog, "unread_count", None)
            if raw_unread is None and raw_dlg is not None:
                raw_unread = getattr(raw_dlg, "unread_count", 0)
            unread_count = max(0, int(raw_unread or 0))
            read_inbox_max_id = int(getattr(raw_dlg, "read_inbox_max_id", 0) or 0)
            read_outbox_max_id = int(getattr(raw_dlg, "read_outbox_max_id", 0) or 0)
            unread_mark = bool(getattr(raw_dlg, "unread_mark", False))
            msg_id = int(getattr(message, "id", 0) or 0) if message is not None else 0
            if last_from == 1 and msg_id > 0 and read_inbox_max_id >= msg_id and not unread_mark:
                unread_count = 0
            found.append(
                {
                    "telegram_user_id": int(entity.id),
                    "username": getattr(entity, "username", None),
                    "name": dialog.name or _person_name(entity),
                    "peer_type": "user",
                    "unread_count": unread_count,
                    "telegram_message_id": (int(getattr(message, "id", 0)) or None) if message is not None else None,
                    "last_message_preview": preview,
                    "last_message_at": sent_at,
                    "last_from_peer": last_from,
                    "read_inbox_max_id": read_inbox_max_id,
                    "read_outbox_max_id": read_outbox_max_id,
                }
            )
            if len(found) >= cap:
                break
        return found

    async def _search(self, client, query: str, limit: int) -> list:
        from telethon.tl.types import User

        q = (query or "").strip()
        if q.startswith("@"):
            return await self._resolve_username(client, q)
        needle = q.casefold()
        found = []
        async for dialog in client.iter_dialogs():
            if not dialog.is_user:
                continue
            entity = dialog.entity
            if not isinstance(entity, User):
                continue
            username = getattr(entity, "username", None)
            if _is_blocked_private_peer(
                getattr(entity, "id", None),
                username,
                is_self=bool(getattr(entity, "is_self", False)),
                is_bot=bool(getattr(entity, "bot", False)),
            ):
                continue
            name = dialog.name or ""
            if needle:
                blob = " ".join((name, username or "", str(entity.id))).casefold()
                if needle not in blob:
                    continue
            read_outbox_max_id = int(
                getattr(getattr(dialog, "dialog", None), "read_outbox_max_id", 0) or 0
            )
            found.append(
                {
                    "telegram_user_id": entity.id,
                    "username": username,
                    "name": name,
                    "read_outbox_max_id": read_outbox_max_id,
                }
            )
            if len(found) >= limit:
                break
        return found

    @staticmethod
    def _normalize_peer_target(peer_id):
        if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit():
            return int(peer_id)
        return str(peer_id).strip()

    async def _run_peer_rpc(
        self,
        session_path: str,
        peer_id,
        call_fn,
        *,
        timeout_msg: str,
        error_msg: str,
    ):
        target = self._normalize_peer_target(peer_id)
        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                try:
                    return await asyncio.wait_for(
                        call_fn(client, target), timeout=self._rpc_timeout
                    )
                except Exception as first_exc:
                    if (
                        isinstance(target, int)
                        and "could not find the input entity" in str(first_exc).casefold()
                        and session_path not in self._warmed_dialogs
                    ):
                        try:
                            await asyncio.wait_for(
                                client.get_dialogs(limit=150), timeout=self._rpc_timeout
                            )
                            self._warmed_dialogs.add(session_path)
                        except Exception:
                            pass
                        return await asyncio.wait_for(
                            call_fn(client, target), timeout=self._rpc_timeout
                        )
                    raise
            except GatewayError:
                raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                await self._drop_zombie_client_unlocked(session_path)
                raise GatewayError(str(exc) or timeout_msg) from exc
            except Exception as exc:
                if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                    await self._evict_client_unlocked(session_path)
                raise GatewayError(str(exc) or error_msg) from exc
            finally:
                if owned:
                    await self._close(session_path)

    async def get_requirements_to_contact(
        self,
        session_path: str,
        usernames_or_peers: list[str],
    ) -> dict[str, dict]:
        """Batch pre-flight check via Telethon users.getRequirementsToContact ($0 Stars policy)."""
        items = list(usernames_or_peers or [])
        if not items:
            return {}
        results: dict[str, dict] = {
            str(p): {"kind": "unknown", "stars_amount": 0} for p in items
        }

        try:
            from telethon.tl.functions import users as tl_users

            req_cls = getattr(tl_users, "GetRequirementsToContactRequest", None)
        except Exception:
            req_cls = None
        if req_cls is None:
            return results

        from telethon import utils as tl_utils
        from app.tg_outreach_guards import is_private_human_tg_target

        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                resolved_pairs: list[tuple[str, object]] = []
                for raw_peer in items:
                    key = str(raw_peer)
                    target = self._normalize_peer_target(raw_peer)
                    static_meta = (
                        {"peer_id": target}
                        if isinstance(target, int)
                        else {"username": target}
                    )
                    ok_static, static_reason = is_private_human_tg_target(static_meta)
                    if not ok_static:
                        results[key] = {
                            "kind": "unknown",
                            "stars_amount": 0,
                            "error_tag": static_reason,
                        }
                        continue
                    try:
                        get_inp_fn = getattr(client, "get_input_entity", None)
                        get_ent_fn = getattr(client, "get_entity", None)
                        if callable(get_inp_fn):
                            ent = await asyncio.wait_for(
                                get_inp_fn(target), timeout=self._rpc_timeout
                            )
                        elif callable(get_ent_fn):
                            ent = await asyncio.wait_for(
                                get_ent_fn(target), timeout=self._rpc_timeout
                            )
                        else:
                            continue
                    except Exception as exc:
                        parsed_err = parse_contact_requirement_error(exc)
                        if parsed_err is not None:
                            results[key] = dict(parsed_err)
                            continue
                        if _classify_session_error(exc).get("health") in (
                            "unauthorized",
                            "banned",
                            "frozen",
                        ):
                            await self._evict_client_unlocked(session_path)
                            raise GatewayError(str(exc) or "Сессия Telegram недоступна") from exc
                        if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
                            await self._drop_zombie_client_unlocked(session_path)
                            results[key] = {
                                "kind": "unknown",
                                "stars_amount": 0,
                                "error_tag": "rpc_timeout",
                            }
                            break
                        results[key] = {
                            "kind": "unknown",
                            "stars_amount": 0,
                            "error_tag": exc.__class__.__name__,
                        }
                        continue

                    ok_ent, ent_reason = is_private_human_tg_target(ent)
                    if not ok_ent:
                        results[key] = {
                            "kind": "unknown",
                            "stars_amount": 0,
                            "error_tag": ent_reason,
                        }
                        continue
                    try:
                        inp_user = tl_utils.get_input_user(ent)
                    except TypeError:
                        # Non-user input peer (channel/chat) or test SimpleNamespace mock.
                        if type(ent).__name__ in (
                            "InputPeerChannel",
                            "InputPeerChat",
                            "Channel",
                            "Chat",
                        ):
                            results[key] = {
                                "kind": "unknown",
                                "stars_amount": 0,
                                "error_tag": "blocked_non_private_chat",
                            }
                            continue
                        inp_user = ent
                    resolved_pairs.append((key, inp_user))

                batch_size = 50
                for start in range(0, len(resolved_pairs), batch_size):
                    chunk = resolved_pairs[start : start + batch_size]
                    chunk_keys = [k for k, _ in chunk]
                    chunk_inputs = [u for _, u in chunk]
                    try:
                        resp = await asyncio.wait_for(
                            client(req_cls(id=chunk_inputs)),
                            timeout=self._rpc_timeout,
                        )
                        resp_items = list(resp or ())
                        for idx, k in enumerate(chunk_keys):
                            if idx < len(resp_items):
                                results[k] = _classify_tl_contact_requirement(resp_items[idx])
                    except Exception as exc:
                        parsed_err = parse_contact_requirement_error(exc)
                        if parsed_err is not None:
                            for k in chunk_keys:
                                results[k] = dict(parsed_err)
                            continue
                        if _classify_session_error(exc).get("health") in (
                            "unauthorized",
                            "banned",
                            "frozen",
                        ):
                            await self._evict_client_unlocked(session_path)
                            raise GatewayError(str(exc) or "Сессия Telegram недоступна") from exc
                        if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
                            await self._drop_zombie_client_unlocked(session_path)
                            for k in chunk_keys:
                                results[k] = {
                                    "kind": "unknown",
                                    "stars_amount": 0,
                                    "error_tag": "rpc_timeout",
                                }
                            break
                        for k in chunk_keys:
                            results[k] = {
                                "kind": "unknown",
                                "stars_amount": 0,
                                "error_tag": exc.__class__.__name__,
                            }
            finally:
                if owned:
                    await self._close(session_path)
        return results

    async def send_message(
        self,
        session_path: str,
        peer_id,
        text: str,
        reply_to=None,
        image_path: str | None = None,
        schedule_date=None,
    ) -> dict:
        from app.tg_outreach_guards import is_private_human_tg_target

        body = (text or "").strip()
        clean_img = (image_path or "").strip() or None
        if not body and not clean_img:
            raise GatewayError("Напишите сообщение")
        parsed_schedule = _parse_schedule_date(schedule_date)
        schedule_label = _format_schedule_date_label(parsed_schedule)
        target = self._normalize_peer_target(peer_id)
        static_meta = (
            {"peer_id": target}
            if isinstance(target, int)
            else {"username": target}
        )
        ok_static, _static_reason = is_private_human_tg_target(static_meta)
        if not ok_static:
            raise GatewayError(
                "blocked_non_private_chat",
                error="blocked_non_private_chat",
                error_tag="blocked_non_private_chat",
            )
        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                kwargs: dict = {"reply_to": int(reply_to)} if reply_to else {}
                if parsed_schedule is not None:
                    kwargs["schedule"] = parsed_schedule

                get_entity_fn = getattr(client, "get_entity", None)
                if callable(get_entity_fn):
                    try:
                        resolved_entity = await asyncio.wait_for(
                            get_entity_fn(target), timeout=self._rpc_timeout
                        )
                    except Exception as ent_exc:
                        if (
                            isinstance(target, int)
                            and "could not find the input entity" in str(ent_exc).casefold()
                            and session_path not in self._warmed_dialogs
                        ):
                            try:
                                await asyncio.wait_for(
                                    client.get_dialogs(limit=150), timeout=self._rpc_timeout
                                )
                                self._warmed_dialogs.add(session_path)
                            except Exception as warm_exc:
                                logger.debug("Dialog warmup before get_entity failed: %s", warm_exc)
                            resolved_entity = await asyncio.wait_for(
                                get_entity_fn(target), timeout=self._rpc_timeout
                            )
                        else:
                            raise
                    ok_ent, _ent_reason = is_private_human_tg_target(resolved_entity)
                    if not ok_ent:
                        raise GatewayError(
                            "blocked_non_private_chat",
                            error="blocked_non_private_chat",
                            error_tag="blocked_non_private_chat",
                        )

                async def _do_send():
                    if clean_img:
                        from app.db import resolve_outreach_media

                        media_target = resolve_outreach_media(clean_img)
                        return await client.send_file(
                            target,
                            str(media_target),
                            caption=body or None,
                            **kwargs,
                        )
                    return await client.send_message(target, body, **kwargs)

                try:
                    msg = await asyncio.wait_for(_do_send(), timeout=self._rpc_timeout)
                except Exception as first_exc:
                    if (
                        isinstance(target, int)
                        and "could not find the input entity" in str(first_exc).casefold()
                        and session_path not in self._warmed_dialogs
                    ):
                        try:
                            await asyncio.wait_for(
                                client.get_dialogs(limit=150), timeout=self._rpc_timeout
                            )
                            self._warmed_dialogs.add(session_path)
                        except Exception:
                            pass
                        msg = await asyncio.wait_for(_do_send(), timeout=self._rpc_timeout)
                    else:
                        raise
            except GatewayError:
                raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                await self._drop_zombie_client_unlocked(session_path)
                raise GatewayError(str(exc) or "Таймаут отправки в Telegram") from exc
            except Exception as exc:
                parsed_req_err = parse_contact_requirement_error(exc)
                if parsed_req_err is not None:
                    raise GatewayError(
                        f"{parsed_req_err['error_tag']}: {exc}",
                        error=parsed_req_err["error_tag"],
                        error_tag=parsed_req_err["error_tag"],
                        contact_requirement=parsed_req_err,
                    ) from exc
                if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                    await self._evict_client_unlocked(session_path)
                raise GatewayError(str(exc) or "Не удалось отправить") from exc
            finally:
                if owned:
                    await self._close(session_path)
            return {
                "telegram_message_id": int(msg.id),
                "text": getattr(msg, "message", None) or body,
                "image_url": clean_img,
                "sent_at": _stamp(getattr(msg, "date", None)),
                "direction": "out",
                "schedule_date": schedule_label,
            }

    async def send_message_by_phone(
        self,
        session_path: str,
        phone: str,
        text: str,
        *,
        first_name: str = "",
        image_path: str | None = None,
        allow_import_contacts: bool = True,
    ) -> dict:
        if not allow_import_contacts:
            raise GatewayError(
                "import_contacts_blocked_non_disposable",
                error="import_contacts_blocked_non_disposable",
                error_tag="import_contacts_blocked_non_disposable",
            )
        body, e164, clean_img, contact_first = _validate_phone_send_inputs(
            phone, text, first_name=first_name, image_path=image_path
        )

        from telethon.tl.functions.contacts import DeleteContactsRequest, ImportContactsRequest
        from telethon.tl.types import Channel, Chat, InputPhoneContact

        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                imported_users: list = []
                try:
                    res = await asyncio.wait_for(
                        client(
                            ImportContactsRequest(
                                [
                                    InputPhoneContact(
                                        client_id=1,
                                        phone=e164,
                                        first_name=contact_first,
                                        last_name="",
                                    )
                                ]
                            )
                        ),
                        timeout=self._rpc_timeout,
                    )
                    imported_users = list(getattr(res, "users", None) or ())
                    candidates = [
                        u
                        for u in imported_users
                        if not isinstance(u, (Chat, Channel))
                        and not getattr(u, "bot", False)
                        and not getattr(u, "deleted", False)
                        and not getattr(u, "is_self", False)
                        and getattr(u, "id", None) is not None
                    ]
                    if not candidates:
                        raise GatewayError(f"Номер {e164} не найден в Telegram")
                    target_user = candidates[0]
                    for imp in list(getattr(res, "imported", None) or ()):
                        if int(getattr(imp, "client_id", 0) or 0) == 1:
                            imp_uid = getattr(imp, "user_id", None)
                            matched_u = next(
                                (u for u in candidates if int(u.id) == int(imp_uid)),
                                None,
                            )
                            if matched_u is not None:
                                target_user = matched_u
                                break

                    if clean_img:
                        from app.db import resolve_outreach_media

                        media_target = resolve_outreach_media(clean_img)
                        msg = await asyncio.wait_for(
                            client.send_file(
                                target_user,
                                str(media_target),
                                caption=body or None,
                            ),
                            timeout=self._rpc_timeout,
                        )
                    else:
                        msg = await asyncio.wait_for(
                            client.send_message(target_user, body),
                            timeout=self._rpc_timeout,
                        )
                finally:
                    if imported_users:
                        try:
                            await asyncio.wait_for(
                                client(DeleteContactsRequest(id=imported_users)),
                                timeout=min(5.0, self._rpc_timeout),
                            )
                        except Exception as del_exc:
                            logger.warning("DeleteContactsRequest cleanup failed: %s", del_exc)
            except GatewayError:
                raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                await self._drop_zombie_client_unlocked(session_path)
                raise GatewayError(str(exc) or "Таймаут отправки по телефону в Telegram") from exc
            except Exception as exc:
                if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                    await self._evict_client_unlocked(session_path)
                raise GatewayError(str(exc) or "Не удалось отправить по телефону") from exc
            finally:
                if owned:
                    await self._close(session_path)

            raw_uname = str(getattr(target_user, "username", "") or "").strip().lstrip("@")
            if not raw_uname:
                for extra in getattr(target_user, "usernames", None) or ():
                    if getattr(extra, "active", True):
                        handle = str(getattr(extra, "username", "") or "").strip().lstrip("@")
                        if handle:
                            raw_uname = handle
                            break
            return {
                "telegram_message_id": int(msg.id),
                "telegram_user_id": int(target_user.id),
                "username": raw_uname or None,
                "text": getattr(msg, "message", None) or body,
                "sent_at": _stamp(getattr(msg, "date", None)),
                "direction": "out",
            }

    async def edit_message(
        self, session_path: str, peer_id, telegram_message_id: int, text: str
    ) -> dict:
        body = (text or "").strip()
        if not body:
            raise GatewayError("Напишите сообщение")
        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                target = (
                    int(peer_id)
                    if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
                    else str(peer_id).strip()
                )
                msg = await asyncio.wait_for(
                    client.edit_message(target, int(telegram_message_id), body),
                    timeout=self._rpc_timeout,
                )
            except GatewayError:
                raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                await self._drop_zombie_client_unlocked(session_path)
                raise GatewayError(str(exc) or "Таймаут редактирования в Telegram") from exc
            except Exception as exc:
                if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                    await self._evict_client_unlocked(session_path)
                raise GatewayError(str(exc) or "Не удалось отредактировать сообщение") from exc
            finally:
                if owned:
                    await self._close(session_path)
            edit_dt = getattr(msg, "edit_date", None) if msg is not None else None
            edited_at = _stamp(edit_dt) if edit_dt is not None else utc_now()
            return {
                "telegram_message_id": int(telegram_message_id),
                "text": body,
                "edited_at": edited_at,
            }

    async def send_media_message(
        self,
        session_path: str,
        peer_id,
        file_path: str,
        *,
        media_type: str = "document",
        caption: str = "",
        reply_to=None,
        duration: int | None = None,
        schedule_date=None,
    ) -> dict:
        clean_path = str(file_path or "").strip()
        if not clean_path:
            raise GatewayError("Выберите файл для отправки")
        body = (caption or "").strip()
        parsed_schedule = _parse_schedule_date(schedule_date)
        schedule_label = _format_schedule_date_label(parsed_schedule)
        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                target = self._normalize_peer_target(peer_id)
                kwargs: dict = {
                    "caption": body or None,
                    "voice_note": media_type == "voice",
                    "video_note": media_type == "video_note",
                }
                if reply_to:
                    kwargs["reply_to"] = int(reply_to)
                if parsed_schedule is not None:
                    kwargs["schedule"] = parsed_schedule

                async def _do_send_media():
                    return await client.send_file(target, clean_path, **kwargs)

                try:
                    msg = await asyncio.wait_for(_do_send_media(), timeout=self._rpc_timeout)
                except Exception as first_exc:
                    if (
                        isinstance(target, int)
                        and "could not find the input entity" in str(first_exc).casefold()
                        and session_path not in self._warmed_dialogs
                    ):
                        try:
                            await asyncio.wait_for(
                                client.get_dialogs(limit=150), timeout=self._rpc_timeout
                            )
                            self._warmed_dialogs.add(session_path)
                        except Exception:
                            pass
                        msg = await asyncio.wait_for(_do_send_media(), timeout=self._rpc_timeout)
                    else:
                        raise
            except GatewayError:
                raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                await self._drop_zombie_client_unlocked(session_path)
                raise GatewayError(str(exc) or "Таймаут отправки медиа в Telegram") from exc
            except Exception as exc:
                if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                    await self._evict_client_unlocked(session_path)
                raise GatewayError(str(exc) or "Не удалось отправить медиа") from exc
            finally:
                if owned:
                    await self._close(session_path)
            return {
                "telegram_message_id": int(msg.id),
                "text": getattr(msg, "message", None) if getattr(msg, "message", None) is not None else body,
                "media_type": media_type,
                "media_duration": duration,
                "sent_at": _stamp(getattr(msg, "date", None)),
                "direction": "out",
                "reply_to_telegram_message_id": int(reply_to) if reply_to else None,
                "schedule_date": schedule_label,
            }

    async def send_reaction(
        self, session_path: str, peer_id, msg_id: int, emoji: str | None
    ) -> dict:
        from telethon.tl.functions.messages import SendReactionRequest
        from telethon.tl.types import ReactionEmoji

        clean_emoji = str(emoji).strip() if emoji and str(emoji).strip() else None
        reaction = [ReactionEmoji(emoticon=clean_emoji)] if clean_emoji else []

        async def _call(client, target):
            entity = await client.get_input_entity(target)
            await client(
                SendReactionRequest(
                    peer=entity,
                    msg_id=int(msg_id),
                    reaction=reaction,
                )
            )
            return target

        target = await self._run_peer_rpc(
            session_path,
            peer_id,
            _call,
            timeout_msg="Таймаут отправки реакции в Telegram",
            error_msg="Не удалось поставить реакцию",
        )
        return {
            "peer_id": target,
            "telegram_message_id": int(msg_id),
            "emoji": clean_emoji,
            "ok": True,
        }

    async def forward_message(
        self, session_path: str, from_peer_id, msg_id: int, to_peer_id
    ) -> dict:
        from telethon.tl.functions.messages import ForwardMessagesRequest

        to_target = self._normalize_peer_target(to_peer_id)

        async def _call(client, from_target):
            from_entity = await client.get_input_entity(from_target)
            to_entity = await client.get_input_entity(to_target)
            res = await client(
                ForwardMessagesRequest(
                    from_peer=from_entity,
                    id=[int(msg_id)],
                    to_peer=to_entity,
                )
            )
            new_id = None
            for upd in getattr(res, "updates", None) or ():
                cand_id = getattr(upd, "id", None)
                if cand_id is None and getattr(upd, "message", None) is not None:
                    cand_id = getattr(upd.message, "id", None)
                if cand_id is not None:
                    new_id = int(cand_id)
                    break
            return {
                "telegram_message_id": new_id,
                "from_peer_id": from_target,
                "to_peer_id": to_target,
                "source_message_id": int(msg_id),
                "sent_at": utc_now(),
                "direction": "out",
                "ok": True,
            }

        return await self._run_peer_rpc(
            session_path,
            from_peer_id,
            _call,
            timeout_msg="Таймаут пересылки сообщения в Telegram",
            error_msg="Не удалось переслать сообщение",
        )

    async def delete_message(
        self, session_path: str, peer_id, msg_id: int, revoke: bool = True
    ) -> dict:
        async def _call(client, target):
            await client.delete_messages(target, [int(msg_id)], revoke=bool(revoke))
            return target

        target = await self._run_peer_rpc(
            session_path,
            peer_id,
            _call,
            timeout_msg="Таймаут удаления сообщения в Telegram",
            error_msg="Не удалось удалить сообщение",
        )
        return {
            "peer_id": target,
            "telegram_message_id": int(msg_id),
            "revoke": bool(revoke),
            "deleted": True,
            "ok": True,
        }

    async def pin_message(
        self, session_path: str, peer_id, msg_id: int, unpin: bool = False
    ) -> dict:
        async def _call(client, target):
            if unpin:
                await client.unpin_message(target, int(msg_id))
            else:
                await client.pin_message(target, int(msg_id))
            return target

        target = await self._run_peer_rpc(
            session_path,
            peer_id,
            _call,
            timeout_msg="Таймаут закрепления сообщения в Telegram",
            error_msg="Не удалось закрепить сообщение",
        )
        return {
            "peer_id": target,
            "telegram_message_id": int(msg_id),
            "unpin": bool(unpin),
            "is_pinned": not bool(unpin),
            "ok": True,
        }

    async def send_typing_action(
        self, session_path: str, peer_id, action: str = "typing"
    ) -> dict:
        from telethon.tl.functions.messages import SetTypingRequest
        from telethon.tl.types import (
            SendMessageCancelAction,
            SendMessageRecordAudioAction,
            SendMessageRecordRoundAction,
            SendMessageTypingAction,
        )

        action_map = {
            "typing": SendMessageTypingAction,
            "record_audio": SendMessageRecordAudioAction,
            "record_round": SendMessageRecordRoundAction,
            "cancel": SendMessageCancelAction,
        }
        clean_action = str(action or "typing").strip().lower()
        tl_cls = action_map.get(clean_action)
        if tl_cls is None:
            raise GatewayError(f"Неподдерживаемое действие набора: {action}")

        async def _call(client, target):
            entity = await client.get_input_entity(target)
            await client(SetTypingRequest(peer=entity, action=tl_cls()))
            return target

        target = await self._run_peer_rpc(
            session_path,
            peer_id,
            _call,
            timeout_msg="Таймаут отправки статуса набора",
            error_msg="Не удалось отправить статус набора",
        )
        return {
            "peer_id": target,
            "action": clean_action,
            "ok": True,
        }

    async def download_message_media(
        self, session_path: str, peer_id, telegram_message_id: int, dest_path: str
    ) -> dict | None:
        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                target = (
                    int(peer_id)
                    if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
                    else str(peer_id).strip()
                )
                msg = await asyncio.wait_for(
                    client.get_messages(target, ids=int(telegram_message_id)),
                    timeout=self._rpc_timeout,
                )
                if isinstance(msg, list):
                    msg = msg[0] if msg else None
                if msg is None:
                    return None
                Path(dest_path).parent.mkdir(parents=True, exist_ok=True)
                saved = await asyncio.wait_for(
                    client.download_media(msg, file=str(dest_path)),
                    timeout=self._rpc_timeout * 2,
                )
                if not saved:
                    return None
                media_info = _extract_message_media(msg)
                return {
                    "file_path": str(saved),
                    "media_type": media_info["media_type"] or "document",
                    "media_mime": media_info["media_mime"],
                    "media_filename": media_info["media_filename"] or Path(str(saved)).name,
                    "media_duration": media_info["media_duration"],
                    "media_waveform": media_info.get("media_waveform"),
                }
            except Exception:
                return None
            finally:
                if owned:
                    await self._close(session_path)

    def _set_avatar_cooldown(self, cache_key: tuple[str, str], seconds: float) -> None:
        now = time.monotonic()
        if len(self._avatar_cooldowns) > 4096:
            expired = [k for k, exp in self._avatar_cooldowns.items() if exp <= now]
            for k in expired:
                self._avatar_cooldowns.pop(k, None)
            if len(self._avatar_cooldowns) > 4096:
                self._avatar_cooldowns.clear()
        self._avatar_cooldowns[cache_key] = now + max(1.0, float(seconds))

    def _set_avatar_outcome(self, cache_key: tuple[str, str], outcome: str) -> None:
        if len(self._avatar_last_outcomes) > 4096:
            self._avatar_last_outcomes.clear()
        self._avatar_last_outcomes[cache_key] = outcome

    def get_avatar_outcome(self, session_path: str, peer_id: int | str) -> str | None:
        target = (
            int(peer_id)
            if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
            else str(peer_id).strip()
        )
        return self._avatar_last_outcomes.get((session_path, str(target)))

    def was_avatar_transient_miss(self, session_path: str, peer_id: int | str) -> bool:
        return self.get_avatar_outcome(session_path, peer_id) in ("transient", "busy")

    @staticmethod
    def _cleanup_empty_avatar_file(dest_path: str) -> None:
        try:
            p = Path(dest_path)
            if p.exists() and p.is_file() and (p.stat().st_size <= 64 or p.name.startswith(".tmp_")):
                p.unlink(missing_ok=True)
        except Exception:
            pass

    async def _resolve_avatar_entity(
        self,
        client,
        session_path: str,
        target: int | str,
        *,
        username: str | None = None,
    ):
        try:
            return await asyncio.wait_for(
                client.get_entity(target), timeout=self._avatar_timeout
            )
        except Exception as first_exc:
            if (
                isinstance(target, int)
                and "could not find the input entity" in str(first_exc).casefold()
            ):
                if session_path not in self._warmed_dialogs:
                    try:
                        await asyncio.wait_for(
                            client.get_dialogs(limit=150),
                            timeout=self._avatar_timeout,
                        )
                        self._warmed_dialogs.add(session_path)
                    except Exception:
                        pass
                    try:
                        return await asyncio.wait_for(
                            client.get_entity(target), timeout=self._avatar_timeout
                        )
                    except Exception:
                        pass
                clean_un = str(username or "").strip().lstrip("@")
                if clean_un:
                    return await asyncio.wait_for(
                        client.get_entity(clean_un), timeout=self._avatar_timeout
                    )
            raise

    async def download_profile_photo(
        self,
        session_path: str,
        peer_id: int | str,
        dest_path: str,
        *,
        username: str | None = None,
    ) -> str | None:
        target = (
            int(peer_id)
            if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
            else str(peer_id).strip()
        )
        cache_key = (session_path, str(target))
        if self._avatar_cooldowns.get(cache_key, 0.0) > time.monotonic():
            self._set_avatar_outcome(cache_key, "transient")
            return None

        loop = asyncio.get_running_loop()
        sem = self._avatar_semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self._avatar_max_concurrent)
            self._avatar_semaphores[loop] = sem

        pending_map = self._avatar_pending_by_loop.get(loop)
        if pending_map is None:
            pending_map = {}
            self._avatar_pending_by_loop[loop] = pending_map

        pending_count = pending_map.get(session_path, 0)
        lock = self._session_lock(session_path)
        max_pending = max(2, self._avatar_max_concurrent + 1)
        if pending_count >= max_pending or (lock.locked() and pending_count >= 1):
            self._set_avatar_outcome(cache_key, "busy")
            return None

        pending_map[session_path] = pending_count + 1
        sem_acquired = False
        lock_acquired = False
        owned = False
        try:
            try:
                await asyncio.wait_for(
                    sem.acquire(), timeout=self._avatar_lock_timeout
                )
                sem_acquired = True
            except asyncio.TimeoutError:
                self._set_avatar_outcome(cache_key, "busy")
                return None

            try:
                await asyncio.wait_for(
                    lock.acquire(), timeout=self._avatar_lock_timeout
                )
                lock_acquired = True
            except asyncio.TimeoutError:
                self._set_avatar_outcome(cache_key, "busy")
                return None

            client, owned = await asyncio.wait_for(
                self._open(session_path), timeout=self._avatar_timeout
            )
            try:
                entity = await self._resolve_avatar_entity(
                    client, session_path, target, username=username
                )
                Path(dest_path).parent.mkdir(parents=True, exist_ok=True)

                async def _dl():
                    try:
                        return await client.download_profile_photo(
                            entity, file=str(dest_path), download_big=False
                        )
                    except TypeError as exc:
                        if "download_big" not in str(exc):
                            raise
                        return await client.download_profile_photo(
                            entity, file=str(dest_path)
                        )

                saved = await asyncio.wait_for(_dl(), timeout=self._avatar_timeout)
                if (
                    saved
                    and Path(str(saved)).exists()
                    and Path(str(saved)).stat().st_size > 64
                ):
                    self._avatar_cooldowns.pop(cache_key, None)
                    self._set_avatar_outcome(cache_key, "ok")
                    return str(saved)
                self._cleanup_empty_avatar_file(dest_path)
                self._set_avatar_outcome(cache_key, "empty")
                return None
            except asyncio.CancelledError:
                self._cleanup_empty_avatar_file(dest_path)
                raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                self._cleanup_empty_avatar_file(dest_path)
                is_conn_err = isinstance(exc, ConnectionError) or (
                    isinstance(exc, OSError) and not isinstance(exc, TimeoutError)
                )
                if is_conn_err or not client.is_connected():
                    await self._drop_zombie_client_unlocked(session_path)
                self._set_avatar_cooldown(cache_key, self._avatar_error_cooldown)
                self._set_avatar_outcome(cache_key, "transient")
                return None
            except Exception as exc:
                self._cleanup_empty_avatar_file(dest_path)
                if _classify_session_error(exc).get("health") in (
                    "unauthorized",
                    "banned",
                ):
                    await self._evict_client_unlocked(session_path)
                flood_sec = getattr(exc, "seconds", None)
                cooldown = (
                    min(600.0, max(self._avatar_error_cooldown, float(flood_sec)))
                    if isinstance(flood_sec, (int, float)) and flood_sec > 0
                    else self._avatar_error_cooldown
                )
                self._set_avatar_cooldown(cache_key, cooldown)
                self._set_avatar_outcome(cache_key, "transient")
                return None
        except asyncio.CancelledError:
            raise
        except Exception:
            self._cleanup_empty_avatar_file(dest_path)
            self._set_avatar_cooldown(cache_key, self._avatar_error_cooldown)
            self._set_avatar_outcome(cache_key, "transient")
            return None
        finally:
            if lock_acquired:
                lock.release()
            if owned:
                try:
                    await self._close(session_path)
                except Exception:
                    pass
            if sem_acquired:
                sem.release()
            cur_pending = pending_map.get(session_path, 0)
            if cur_pending <= 1:
                pending_map.pop(session_path, None)
            else:
                pending_map[session_path] = cur_pending - 1

    async def fetch_peer_profile(
        self,
        session_path: str,
        peer_id: int | str,
        *,
        username: str | None = None,
    ) -> dict | None:
        from telethon.tl.functions.users import GetFullUserRequest
        from telethon.tl.types import User

        target = (
            int(peer_id)
            if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
            else str(peer_id or "").strip()
        )
        if not target and username:
            target = str(username).strip().lstrip("@")
        if not target:
            return None

        lock = self._session_lock(session_path)
        lock_acquired = False
        client = None
        owned = False
        try:
            try:
                async with asyncio.timeout(2.5):
                    await lock.acquire()
                lock_acquired = True
            except TimeoutError:
                return None

            try:
                client, owned = await asyncio.wait_for(
                    self._open(session_path), timeout=self._avatar_timeout
                )
                entity = await self._resolve_avatar_entity(
                    client, session_path, target, username=username
                )
                if not isinstance(entity, User):
                    return None
                full = await asyncio.wait_for(
                    client(GetFullUserRequest(entity)),
                    timeout=6.0,
                )
                full_user = getattr(full, "full_user", None)
                user_obj = entity
                for candidate in getattr(full, "users", None) or ():
                    if getattr(candidate, "id", None) == getattr(entity, "id", None):
                        user_obj = candidate
                        break

                uname = getattr(user_obj, "username", None)
                if not uname:
                    for un in getattr(user_obj, "usernames", None) or ():
                        if getattr(un, "active", False) and getattr(un, "username", None):
                            uname = un.username
                            break
                clean_uname = str(uname or "").strip().lstrip("@") or None

                raw_phone = str(getattr(user_obj, "phone", None) or "").strip()
                clean_phone = (
                    (raw_phone if raw_phone.startswith("+") else f"+{raw_phone}")
                    if raw_phone
                    else None
                )

                st_obj = getattr(user_obj, "status", None)
                st_name = type(st_obj).__name__ if st_obj is not None else ""
                status_text = None
                if st_name == "UserStatusOnline":
                    status_text = "В сети"
                elif st_name == "UserStatusRecently":
                    status_text = "Был(а) недавно"
                elif st_name == "UserStatusLastWeek":
                    status_text = "Был(а) на этой неделе"
                elif st_name == "UserStatusLastMonth":
                    status_text = "Был(а) в этом месяце"
                elif st_name == "UserStatusOffline":
                    was = getattr(st_obj, "was_online", None)
                    if was is not None:
                        try:
                            if getattr(was, "tzinfo", None) is not None:
                                was = was.astimezone(timezone.utc)
                            status_text = f"Был(а) {was.strftime('%d.%m %H:%M UTC')}"
                        except Exception:
                            status_text = "Не в сети"
                    else:
                        status_text = "Не в сети"

                personal_channel = None
                p_ch_id = getattr(full_user, "personal_channel_id", None)
                if p_ch_id:
                    for ch in getattr(full, "chats", None) or ():
                        if getattr(ch, "id", None) == p_ch_id:
                            ch_u = str(getattr(ch, "username", None) or "").strip().lstrip("@")
                            ch_t = str(getattr(ch, "title", None) or "").strip()
                            personal_channel = (
                                f"@{ch_u} · {ch_t}".strip(" ·")
                                if ch_u
                                else (ch_t or f"channel:{p_ch_id}")
                            )
                            break

                safety_meta = classify_tg_user_safety(user_obj, full_user=full_user)
                bio = str(getattr(full_user, "about", None) or "").strip() or None
                return {
                    "peer_id": int(getattr(user_obj, "id", target)),
                    "username": clean_uname,
                    "first_name": str(getattr(user_obj, "first_name", None) or "").strip() or None,
                    "last_name": str(getattr(user_obj, "last_name", None) or "").strip() or None,
                    "phone": clean_phone,
                    "bio": bio,
                    "status_text": status_text,
                    "last_seen_bucket": safety_meta["bucket"],
                    "last_seen_days": safety_meta["last_seen_days"],
                    "is_premium": bool(getattr(user_obj, "premium", False)),
                    "is_verified": bool(getattr(user_obj, "verified", False)),
                    "is_scam": bool(getattr(user_obj, "scam", False)),
                    "is_fake": bool(getattr(user_obj, "fake", False)),
                    "is_bot": bool(getattr(user_obj, "bot", False)),
                    "common_chats_count": int(getattr(full_user, "common_chats_count", 0) or 0),
                    "personal_channel": personal_channel,
                }
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                is_conn_err = isinstance(exc, ConnectionError) or (
                    isinstance(exc, OSError) and not isinstance(exc, TimeoutError)
                )
                if client is not None and (is_conn_err or not client.is_connected()):
                    await self._drop_zombie_client_unlocked(session_path)
                return None
            except Exception as exc:
                if _classify_session_error(exc).get("health") in (
                    "unauthorized",
                    "banned",
                ):
                    await self._evict_client_unlocked(session_path)
                return None
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        finally:
            if lock_acquired:
                lock.release()
            if owned:
                try:
                    await self._close(session_path)
                except Exception as close_exc:
                    logger.debug("fetch_peer_profile close failed for %s: %s", session_path, close_exc)

    async def inspect_recipient_safety(
        self,
        session_path: str,
        target,
        *,
        max_inactive_days: int = 30,
    ) -> dict[str, Any]:
        """Resolve Telegram entity + optional UserFull to classify activity/safety, failing open on transient errors."""
        fail_open = {
            "safe": True,
            "bucket": "unknown",
            "skip_reason": "",
            "priority": 50,
            "last_seen_days": None,
            "common_chats_count": 0,
            "has_personal_channel": False,
        }
        raw_str = str(target or "").strip() if target is not None else ""
        if not raw_str:
            return fail_open
        norm_target = self._normalize_peer_target(target)

        lock = self._session_lock(session_path)
        lock_acquired = False
        client = None
        owned = False
        try:
            try:
                async with asyncio.timeout(min(5.0, max(1.0, self._rpc_timeout))):
                    await lock.acquire()
                lock_acquired = True
            except TimeoutError:
                return fail_open

            client, owned = await asyncio.wait_for(
                self._open(session_path), timeout=min(self._rpc_timeout, 10.0)
            )
            try:
                entity = await asyncio.wait_for(
                    client.get_entity(norm_target),
                    timeout=min(self._rpc_timeout, 8.0),
                )
            except Exception as first_exc:
                if (
                    isinstance(norm_target, int)
                    and "could not find the input entity" in str(first_exc).casefold()
                    and session_path not in self._warmed_dialogs
                ):
                    try:
                        await asyncio.wait_for(
                            client.get_dialogs(limit=150),
                            timeout=min(self._rpc_timeout, 8.0),
                        )
                        self._warmed_dialogs.add(session_path)
                    except Exception as warm_exc:
                        logger.debug("inspect_recipient_safety dialog warm skipped: %s", warm_exc)
                    entity = await asyncio.wait_for(
                        client.get_entity(norm_target),
                        timeout=min(self._rpc_timeout, 8.0),
                    )
                else:
                    raise

            if entity is None:
                return fail_open

            ent_cls = type(entity).__name__
            if (
                ent_cls in ("Channel", "Chat", "InputPeerChannel", "InputPeerChat")
                or bool(getattr(entity, "broadcast", False))
                or bool(getattr(entity, "megagroup", False))
            ):
                return classify_tg_user_safety(entity, max_inactive_days=max_inactive_days)

            user_obj = entity
            full_user = None
            try:
                from telethon.tl.functions.users import GetFullUserRequest

                if callable(client):
                    full = await asyncio.wait_for(
                        client(GetFullUserRequest(entity)),
                        timeout=4.0,
                    )
                    if full is not None:
                        full_user = getattr(full, "full_user", full)
                        for candidate in getattr(full, "users", None) or ():
                            if getattr(candidate, "id", None) == getattr(entity, "id", None):
                                user_obj = candidate
                                break
            except asyncio.CancelledError:
                raise
            except Exception as full_exc:
                prop_full, is_auth_full = _is_tg_safety_propagating_error(full_exc)
                if prop_full:
                    if is_auth_full:
                        await self._evict_client_unlocked(session_path)
                    raise
                logger.debug("inspect_recipient_safety GetFullUser skipped for %s: %s", norm_target, full_exc)

            return classify_tg_user_safety(
                user_obj,
                full_user=full_user,
                max_inactive_days=max_inactive_days,
            )
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
            is_conn_err = isinstance(exc, ConnectionError) or (
                isinstance(exc, OSError) and not isinstance(exc, TimeoutError)
            )
            if client is not None and (is_conn_err or not client.is_connected()):
                await self._drop_zombie_client_unlocked(session_path)
            logger.debug("inspect_recipient_safety fail-open on transport error for %s: %s", norm_target, exc)
            return fail_open
        except Exception as exc:
            prop_err, is_auth_err = _is_tg_safety_propagating_error(exc)
            if prop_err:
                if is_auth_err:
                    await self._evict_client_unlocked(session_path)
                raise
            logger.debug("inspect_recipient_safety fail-open on error for %s: %s", norm_target, exc)
            return fail_open
        finally:
            if lock_acquired:
                lock.release()
            if owned:
                try:
                    await self._close(session_path)
                except Exception as close_exc:
                    logger.debug("inspect_recipient_safety close failed for %s: %s", session_path, close_exc)

    async def fetch_messages(self, session_path: str, peer_id, limit: int = 50) -> list:
        async with self._session_lock(session_path):
            for attempt in range(2):
                was_cached = (
                    session_path in self._clients
                    and self._clients[session_path].is_connected()
                )
                client, owned = await self._open(session_path)
                try:
                    return await asyncio.wait_for(
                        self._history(client, peer_id, limit, session_path=session_path),
                        timeout=self._rpc_timeout,
                    )
                except GatewayError:
                    raise
                except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                    await self._drop_zombie_client_unlocked(session_path)
                    if was_cached and attempt == 0:
                        continue
                    raise GatewayError(str(exc) or "Таймаут чтения истории") from exc
                except Exception as exc:
                    if _classify_session_error(exc).get("health") in ("unauthorized", "banned"):
                        await self._evict_client_unlocked(session_path)
                    raise GatewayError(str(exc) or "Не удалось прочитать историю") from exc
                finally:
                    if owned:
                        await self._close(session_path)
            raise GatewayError("Не удалось прочитать историю")

    async def fetch_peer_read_outbox_max_id(
        self, session_path: str, peer_id
    ) -> int | None:
        from telethon.tl.functions.messages import GetPeerDialogsRequest
        from telethon.tl.types import InputDialogPeer

        if peer_id is None or isinstance(peer_id, bool):
            return None
        if isinstance(peer_id, int):
            target: int | str = peer_id
        else:
            raw_peer = str(peer_id).strip()
            if not raw_peer:
                return None
            if raw_peer.lstrip("-").isdigit():
                try:
                    target = int(raw_peer)
                except (TypeError, ValueError):
                    return None
            else:
                target = raw_peer
        if not target:
            return None

        timeout_s = min(6.0, float(getattr(self, "_rpc_timeout", 6.0) or 6.0))
        should_close = False
        try:
            async with asyncio.timeout(timeout_s):
                async with self._session_lock(session_path):
                    client = None
                    owned = False
                    try:
                        client, owned = await self._open(session_path)
                        should_close = bool(owned)
                        input_peer = await client.get_input_entity(target)
                        res = await client(
                            GetPeerDialogsRequest(
                                peers=[InputDialogPeer(peer=input_peer)]
                            )
                        )
                        dialogs = getattr(res, "dialogs", None) or []
                        if not dialogs:
                            return None
                        dlg = dialogs[0]
                        return int(getattr(dlg, "read_outbox_max_id", 0) or 0)
                    except asyncio.CancelledError:
                        raise
                    except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                        is_conn_err = isinstance(exc, ConnectionError) or (
                            isinstance(exc, OSError) and not isinstance(exc, TimeoutError)
                        )
                        if client is not None and (is_conn_err or not client.is_connected()):
                            await self._drop_zombie_client_unlocked(session_path)
                        return None
                    except Exception as exc:
                        if _classify_session_error(exc).get("health") in (
                            "unauthorized",
                            "banned",
                        ):
                            await self._evict_client_unlocked(session_path)
                        return None
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            return None
        except Exception:
            return None
        finally:
            if should_close:
                try:
                    await self._close(session_path)
                except Exception:
                    pass

    async def _history(self, client, peer_id, limit: int, session_path: str | None = None) -> list:
        # get_messages is newest-first. A channel or chat id is not a personal dialog.
        from telethon.tl.types import User

        cap = _history_limit(limit)
        warm_key = session_path or f"client:{id(client)}"
        try:
            target = (
                int(peer_id)
                if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
                else str(peer_id).strip()
            )
            try:
                entity = await client.get_entity(target)
            except Exception as first_exc:
                if (
                    isinstance(target, int)
                    and "could not find the input entity" in str(first_exc).casefold()
                    and warm_key not in self._warmed_dialogs
                ):
                    try:
                        await client.get_dialogs(limit=150)
                        self._warmed_dialogs.add(warm_key)
                    except Exception:
                        pass
                    entity = await client.get_entity(target)
                else:
                    raise
        except (GatewayError, asyncio.TimeoutError, TimeoutError, ConnectionError, OSError):
            raise
        except Exception as exc:
            raise GatewayError(str(exc) or "Не удалось открыть диалог") from exc
        if not isinstance(entity, User):
            raise GatewayError("Это не личный диалог")
        try:
            raw = await client.get_messages(entity, limit=cap)
        except (GatewayError, asyncio.TimeoutError, TimeoutError, ConnectionError, OSError):
            raise
        except Exception as exc:
            raise GatewayError(str(exc) or "Не удалось прочитать историю") from exc
        rows = []
        for msg in raw or []:
            mid = getattr(msg, "id", None)
            if mid is None:
                continue
            reply = getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)
            raw_text = getattr(msg, "message", None)
            media_info = _extract_message_media(msg)
            text = "" if (raw_text is None and media_info["media_type"]) else raw_text
            entities = _extract_message_entities(msg)
            entities_json = json.dumps(entities, ensure_ascii=False) if entities else None
            edit_dt = getattr(msg, "edit_date", None)
            edited_at = _stamp(edit_dt) if edit_dt is not None else None
            rows.append(
                {
                    "telegram_message_id": int(mid),
                    "text": text,
                    "sent_at": _stamp(getattr(msg, "date", None)),
                    "direction": "out" if getattr(msg, "out", False) else "in",
                    "reply_to_telegram_message_id": int(reply) if reply else None,
                    "media_type": media_info["media_type"],
                    "media_mime": media_info["media_mime"],
                    "media_filename": media_info["media_filename"],
                    "media_duration": media_info["media_duration"],
                    "media_waveform": media_info.get("media_waveform"),
                    "entities": entities,
                    "entities_json": entities_json,
                    "formatted_html": render_formatted_html(text, entities),
                    "edited_at": edited_at,
                }
            )
        rows.reverse()
        return rows[-cap:]

    async def _maybe_cache_live_voice_media(
        self, payload: dict, message, *, client=None
    ) -> None:
        """Timeout-bounded, non-blocking cache of inbound voice/video_note <= 10 MB for auto-STT."""
        media_type = str(payload.get("media_type") or "").strip().lower()
        if media_type not in _LIVE_STT_MEDIA_TYPES:
            return
        if not _has_stt_api_key():
            return
        declared_size = _extract_message_media_size(message)
        if declared_size is not None and (
            declared_size <= 0 or declared_size > _LIVE_STT_MAX_MEDIA_BYTES
        ):
            return

        client_dl = getattr(client, "download_media", None) if client is not None else None
        msg_dl = getattr(message, "download_media", None)
        if not callable(client_dl) and not callable(msg_dl):
            return

        peer_id = int(payload.get("telegram_user_id") or 0)
        tg_mid = int(payload.get("telegram_message_id") or 0)
        if peer_id <= 0 or tg_mid <= 0:
            return

        ext = _safe_live_media_ext(
            media_type,
            payload.get("media_filename"),
            payload.get("media_mime"),
        )
        dest_name = f"live_{media_type}_{peer_id}_{tg_mid}{ext}"
        media_dir = Path(INBOX_MEDIA_DIR)
        dest_path = media_dir / dest_name

        try:
            if dest_path.is_file():
                existing_size = dest_path.stat().st_size
                if 0 < existing_size <= _LIVE_STT_MAX_MEDIA_BYTES:
                    cached_bytes = await asyncio.to_thread(dest_path.read_bytes)
                    if 0 < len(cached_bytes) <= _LIVE_STT_MAX_MEDIA_BYTES:
                        payload["media_url"] = f"/media/inbox/{dest_path.name}"
                        payload["media_path"] = str(dest_path)
                        payload["media_bytes"] = cached_bytes
                        return
        except OSError:
            pass

        try:
            env_timeout = float(
                os.environ.get("CRMTG_LIVE_STT_DOWNLOAD_TIMEOUT") or _LIVE_STT_DOWNLOAD_TIMEOUT
            )
        except (TypeError, ValueError):
            env_timeout = _LIVE_STT_DOWNLOAD_TIMEOUT
        rpc_cap = float(
            getattr(self, "_rpc_timeout", _LIVE_STT_DOWNLOAD_TIMEOUT)
            or _LIVE_STT_DOWNLOAD_TIMEOUT
        )
        dl_timeout = max(0.05, min(env_timeout, rpc_cap))

        tmp_path = media_dir / f".tmp_{dest_name}.{os.getpid()}.{time.monotonic_ns()}.part"
        try:
            await asyncio.to_thread(media_dir.mkdir, parents=True, exist_ok=True)
            dl_call = (
                client_dl(message, file=str(tmp_path))
                if callable(client_dl)
                else msg_dl(file=str(tmp_path))
            )
            if inspect.isawaitable(dl_call):
                saved = await asyncio.wait_for(dl_call, timeout=dl_timeout)
            else:
                saved = dl_call
            if not saved:
                return

            raw_bytes: bytes | None = None
            if isinstance(saved, (bytes, bytearray, memoryview)):
                cand_bytes = bytes(saved)
                if 0 < len(cand_bytes) <= _LIVE_STT_MAX_MEDIA_BYTES:
                    raw_bytes = cand_bytes
                    await asyncio.to_thread(tmp_path.write_bytes, raw_bytes)
                    await asyncio.to_thread(tmp_path.replace, dest_path)
            else:
                saved_path = Path(str(saved))
                if saved_path.is_file():
                    file_size = saved_path.stat().st_size
                    if 0 < file_size <= _LIVE_STT_MAX_MEDIA_BYTES:
                        raw_bytes = await asyncio.to_thread(saved_path.read_bytes)
                        if saved_path.resolve() == tmp_path.resolve() or (
                            saved_path.parent.resolve() == media_dir.resolve()
                            and saved_path.name.startswith(".tmp_")
                        ):
                            await asyncio.to_thread(saved_path.replace, dest_path)
                        elif saved_path.resolve() != dest_path.resolve():
                            await asyncio.to_thread(shutil.copyfile, saved_path, dest_path)
                    elif saved_path.name.startswith(".tmp_"):
                        try:
                            saved_path.unlink(missing_ok=True)
                        except OSError:
                            pass

            if raw_bytes and 0 < len(raw_bytes) <= _LIVE_STT_MAX_MEDIA_BYTES and dest_path.is_file():
                payload["media_url"] = f"/media/inbox/{dest_path.name}"
                payload["media_path"] = str(dest_path)
                payload["media_bytes"] = raw_bytes
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "Live %s media download timed out after %.2fs (peer_id=%s mid=%s)",
                media_type,
                dl_timeout,
                peer_id,
                tg_mid,
            )
        except Exception as exc:
            logger.debug(
                "Live %s media cache skipped (peer_id=%s mid=%s): %s",
                media_type,
                peer_id,
                tg_mid,
                exc,
            )
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    async def _private_payload(
        self, event, *, is_edit: bool = False, allow_outgoing: bool = False, client=None
    ):
        # Groups and channels are not the inbox. Outgoing requires allow_outgoing=True.
        if not getattr(event, "is_private", False):
            return None
        if getattr(event, "is_group", False) or getattr(event, "is_channel", False):
            return None
        message = getattr(event, "message", None)
        if message is None or getattr(message, "id", None) is None:
            return None
        is_out = bool(getattr(message, "out", False))
        if is_out and not allow_outgoing:
            return None
        if not is_out and allow_outgoing:
            return None

        from telethon.tl.types import User

        peer = None
        self_id = 0
        if is_out:
            get_chat = getattr(event, "get_chat", None)
            if callable(get_chat):
                try:
                    peer = await get_chat()
                except Exception:
                    peer = None
            if peer is None:
                peer = getattr(event, "chat", None)
            getter = getattr(event, "get_sender", None)
            if callable(getter):
                try:
                    cand = await getter()
                except Exception:
                    cand = None
                if getattr(cand, "is_self", False):
                    self_id = int(getattr(cand, "id", 0) or 0)
                elif peer is None:
                    # Fake events in tests without get_chat may supply peer via get_sender.
                    peer = cand
        else:
            getter = getattr(event, "get_sender", None)
            if getter is None:
                return None
            peer = await getter()

        peer_id_val = None
        username = None
        name = ""
        if isinstance(peer, User):
            if getattr(peer, "is_self", False) or getattr(peer, "bot", False):
                return None
            peer_id_val = int(getattr(peer, "id", 0) or 0)
            if self_id and peer_id_val == self_id:
                return None
            username = getattr(peer, "username", None)
            name = _person_name(peer)
        elif is_out:
            if peer is not None and (
                getattr(peer, "is_self", False) or getattr(peer, "bot", False)
            ):
                return None
            raw_peer = getattr(message, "peer_id", None)
            uid = getattr(raw_peer, "user_id", None) or getattr(event, "chat_id", None)
            if uid is None:
                return None
            peer_id_val = int(uid)
            if self_id and peer_id_val == self_id:
                return None
            username = getattr(peer, "username", None) if peer is not None else None
            name = (
                _person_name(peer) if peer is not None else ""
            ) or f"TG {peer_id_val}"
        else:
            return None

        if _is_blocked_private_peer(
            peer_id_val,
            username,
            is_self=bool(peer is not None and getattr(peer, "is_self", False)),
            is_bot=bool(peer is not None and getattr(peer, "bot", False)),
        ):
            return None
        raw_text = getattr(message, "message", None)
        media_info = _extract_message_media(message)
        text = "" if (raw_text is None and media_info["media_type"]) else raw_text
        entities = _extract_message_entities(message)
        entities_json = json.dumps(entities, ensure_ascii=False) if entities else None
        edit_dt = getattr(message, "edit_date", None)
        edited_at = _stamp(edit_dt) if edit_dt is not None else (utc_now() if is_edit else None)
        reply = getattr(getattr(message, "reply_to", None), "reply_to_msg_id", None)
        payload = {
            "telegram_user_id": int(peer_id_val),
            "username": username,
            "name": name,
            "phone": getattr(peer, "phone", None) if peer is not None else None,
            "telegram_message_id": int(message.id),
            "text": text,
            "sent_at": _stamp(getattr(message, "date", None)),
            "direction": "out" if is_out else "in",
            "peer_type": "user",
            "reply_to_telegram_message_id": int(reply) if reply else None,
            "media_type": media_info["media_type"],
            "media_mime": media_info["media_mime"],
            "media_filename": media_info["media_filename"],
            "media_duration": media_info["media_duration"],
            "media_waveform": media_info.get("media_waveform"),
            "entities": entities,
            "entities_json": entities_json,
            "formatted_html": render_formatted_html(text, entities),
            "edited_at": edited_at,
        }
        if is_edit:
            payload["is_edit"] = True
        elif not is_out and media_info["media_type"] in _LIVE_STT_MEDIA_TYPES:
            dl_client = client if client is not None else getattr(event, "client", None)
            await self._maybe_cache_live_voice_media(payload, message, client=dl_client)
        return payload

    async def mark_dialog_read(
        self, session_path: str, peer_id: int, max_id: int | None = None
    ) -> bool:
        try:
            target = int(peer_id)
        except (TypeError, ValueError):
            return False
        if target <= 0:
            return False
        max_id_arg = None
        if max_id is not None:
            try:
                parsed_max = int(max_id)
                if parsed_max > 0:
                    max_id_arg = parsed_max
            except (TypeError, ValueError):
                max_id_arg = None

        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                from telethon.tl.types import Channel, Chat

                async def _resolve_and_ack():
                    entity = None
                    try:
                        entity = await client.get_entity(target)
                    except Exception:
                        entity = target
                    if isinstance(entity, (Channel, Chat)):
                        return False
                    ack_fn = getattr(client, "send_read_acknowledge", None)
                    if ack_fn is None:
                        return False
                    if max_id_arg is not None:
                        await ack_fn(entity, max_id=max_id_arg)
                    else:
                        await ack_fn(entity)
                    return True

                try:
                    return bool(
                        await asyncio.wait_for(_resolve_and_ack(), timeout=self._rpc_timeout)
                    )
                except Exception as first_exc:
                    if (
                        "could not find the input entity" in str(first_exc).casefold()
                        and session_path not in self._warmed_dialogs
                    ):
                        try:
                            await asyncio.wait_for(
                                client.get_dialogs(limit=150), timeout=self._rpc_timeout
                            )
                            self._warmed_dialogs.add(session_path)
                        except Exception:
                            pass
                        return bool(
                            await asyncio.wait_for(_resolve_and_ack(), timeout=self._rpc_timeout)
                        )
                    raise
            except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError):
                await self._drop_zombie_client_unlocked(session_path)
                return False
            except Exception as exc:
                if _classify_session_error(exc).get("health") in ("unauthorized", "banned"):
                    await self._evict_client_unlocked(session_path)
                return False
            finally:
                if owned:
                    await self._close(session_path)

    async def watch_private(
        self, session_path: str, on_message, on_read=None, on_outgoing=None
    ) -> None:
        from telethon import events

        try:
            from telethon import tl
        except Exception:
            tl = None

        async with self._session_lock(session_path):
            client, _owned = await self._open(session_path)
            self._loop = asyncio.get_running_loop()

            async def handler(event):
                payload = await self._private_payload(event, client=client)
                if payload is None:
                    return
                await on_message(payload)

            async def edit_handler(event):
                payload = await self._private_payload(event, is_edit=True)
                if payload is None:
                    return
                await on_message(payload)

            async def outgoing_handler(event):
                if on_outgoing is None:
                    return
                payload = await self._private_payload(event, allow_outgoing=True)
                if payload is None:
                    return
                res = on_outgoing(payload)
                if asyncio.iscoroutine(res):
                    await res

            async def raw_handler(event):
                if on_read is None or event is None:
                    return
                outbox_cls = getattr(getattr(tl, "types", None), "UpdateReadHistoryOutbox", None)
                inbox_cls = getattr(getattr(tl, "types", None), "UpdateReadHistoryInbox", None)
                is_outbox_read = (
                    isinstance(event, outbox_cls)
                    if outbox_cls is not None
                    else event.__class__.__name__ == "UpdateReadHistoryOutbox"
                )
                is_inbox_read = (
                    isinstance(event, inbox_cls)
                    if inbox_cls is not None
                    else event.__class__.__name__ == "UpdateReadHistoryInbox"
                )
                if not is_outbox_read and not is_inbox_read:
                    return
                peer = getattr(event, "peer", None)
                user_id = getattr(peer, "user_id", None)
                max_id = int(getattr(event, "max_id", 0) or 0)
                if user_id is None or max_id <= 0:
                    return
                if is_outbox_read:
                    read_payload = {
                        "telegram_user_id": int(user_id),
                        "read_outbox_max_id": max_id,
                    }
                else:
                    read_payload = {
                        "telegram_user_id": int(user_id),
                        "read_inbox_max_id": max_id,
                        "unread_count": 0,
                    }
                res = on_read(read_payload)
                if asyncio.iscoroutine(res):
                    await res

            supports_edit = hasattr(client, "get_messages")
            client.add_event_handler(handler, events.NewMessage(incoming=True))
            client.add_event_handler(raw_handler, events.Raw)
            if supports_edit:
                client.add_event_handler(edit_handler, events.MessageEdited(incoming=True))
            if on_outgoing is not None:
                client.add_event_handler(outgoing_handler, events.NewMessage(outgoing=True))
            try:
                # Difference only: a long outage can miss updates Telegram already dropped.
                try:
                    await asyncio.wait_for(client.catch_up(), timeout=self._rpc_timeout)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                listening_event(self, session_path).set()
            except Exception:
                client.remove_event_handler(handler)
                if supports_edit:
                    client.remove_event_handler(edit_handler)
                if on_outgoing is not None:
                    client.remove_event_handler(outgoing_handler)
                client.remove_event_handler(raw_handler)
                if self._clients.get(session_path) is client:
                    self._clients.pop(session_path, None)
                await self._safe_disconnect(client)
                raise

        try:
            await client.run_until_disconnected()
        finally:
            client.remove_event_handler(handler)
            if supports_edit:
                client.remove_event_handler(edit_handler)
            if on_outgoing is not None:
                client.remove_event_handler(outgoing_handler)
            client.remove_event_handler(raw_handler)
            if self._clients.get(session_path) is client:
                self._clients.pop(session_path, None)
            await self._safe_disconnect(client)

    async def _resolve_username(self, client, query: str) -> list:
        from telethon.tl.types import User

        try:
            entity = await client.get_entity(query)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                raise
            if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
                raise
            return []
        if not isinstance(entity, User):
            return []
        if _is_blocked_private_peer(
            getattr(entity, "id", None),
            getattr(entity, "username", None),
            is_self=bool(getattr(entity, "is_self", False)),
            is_bot=bool(getattr(entity, "bot", False)),
        ):
            return []
        return [
            {
                "telegram_user_id": entity.id,
                "username": entity.username,
                "name": _person_name(entity) or (entity.username or ""),
            }
        ]

    async def list_folders(self, session_path: str) -> list:
        async with self._session_lock(session_path):
            for attempt in range(2):
                was_cached = (
                    session_path in self._clients
                    and self._clients[session_path].is_connected()
                )
                client, owned = await self._open(session_path)
                try:
                    items = await asyncio.wait_for(
                        self._dialog_filters(client), timeout=self._rpc_timeout
                    )
                    return [_folder_row(item) for item in items]
                except GatewayError:
                    raise
                except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                    await self._drop_zombie_client_unlocked(session_path)
                    if was_cached and attempt == 0:
                        continue
                    raise GatewayError(str(exc) or "Таймаут чтения папок") from exc
                except Exception as exc:
                    if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                        await self._evict_client_unlocked(session_path)
                    raise GatewayError(str(exc) or "Не удалось прочитать папки") from exc
                finally:
                    if owned:
                        await self._close(session_path)
            raise GatewayError("Не удалось прочитать папки")

    async def folder_peers(self, session_path: str, telegram_folder_id: int) -> list:
        async with self._session_lock(session_path):
            for attempt in range(2):
                was_cached = (
                    session_path in self._clients
                    and self._clients[session_path].is_connected()
                )
                client, owned = await self._open(session_path)
                try:
                    return await asyncio.wait_for(
                        self._explicit_users(client, int(telegram_folder_id)),
                        timeout=self._rpc_timeout,
                    )
                except GatewayError:
                    raise
                except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                    await self._drop_zombie_client_unlocked(session_path)
                    if was_cached and attempt == 0:
                        continue
                    raise GatewayError(str(exc) or "Таймаут чтения папки") from exc
                except Exception as exc:
                    if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                        await self._evict_client_unlocked(session_path)
                    raise GatewayError(str(exc) or "Не удалось прочитать папку") from exc
                finally:
                    if owned:
                        await self._close(session_path)
            raise GatewayError("Не удалось прочитать папку")

    async def list_groups(self, session_path: str, limit: int = 0) -> list[dict]:
        async with self._session_lock(session_path):
            for attempt in range(2):
                was_cached = (
                    session_path in self._clients
                    and self._clients[session_path].is_connected()
                )
                client, owned = await self._open(session_path)
                try:
                    eff_limit = 0 if int(limit) <= 0 else max(1, min(int(limit), 5000))
                    eff_timeout = max(float(getattr(self, "_rpc_timeout", 30.0) or 30.0), 90.0)
                    return await asyncio.wait_for(
                        self._iter_groups(client, limit=eff_limit),
                        timeout=eff_timeout,
                    )
                except GatewayError:
                    raise
                except (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as exc:
                    await self._drop_zombie_client_unlocked(session_path)
                    if was_cached and attempt == 0:
                        continue
                    raise GatewayError(str(exc) or "Таймаут чтения групп") from exc
                except Exception as exc:
                    if _classify_session_error(exc).get("health") in ("unauthorized", "banned", "frozen"):
                        await self._evict_client_unlocked(session_path)
                    raise GatewayError(str(exc) or "Не удалось прочитать группы") from exc
                finally:
                    if owned:
                        await self._close(session_path)
            raise GatewayError("Не удалось прочитать группы")

    async def _iter_groups(self, client, limit: int = 0) -> list[dict]:
        eff_limit: int | None = None if limit is None or int(limit) <= 0 else max(1, min(int(limit), 5000))
        iter_fn = client.iter_dialogs
        try:
            sig = inspect.signature(iter_fn)
            params = sig.parameters
            supports_archived = "archived" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            supports_archived = False

        passes: tuple[tuple[bool | None, bool], ...] = (
            ((False, False), (True, True)) if supports_archived else ((None, False),)
        )
        items: list[dict] = []
        seen_ids: set[int] = set()
        for archived_arg, default_archived in passes:
            kwargs: dict[str, Any] = {"limit": eff_limit}
            if archived_arg is not None:
                kwargs["archived"] = archived_arg
            async for dialog in iter_fn(**kwargs):
                if getattr(dialog, "is_user", False):
                    continue
                is_group = bool(getattr(dialog, "is_group", False))
                is_channel = bool(getattr(dialog, "is_channel", False))
                if not is_group and not is_channel:
                    continue
                entity = getattr(dialog, "entity", None)
                peer_id = int(getattr(dialog, "id", 0) or getattr(entity, "id", 0) or 0)
                if peer_id in seen_ids:
                    continue
                seen_ids.add(peer_id)
                raw_title = getattr(dialog, "name", None) or getattr(entity, "title", None) or ""
                title = str(raw_title).strip()
                raw_uname = getattr(entity, "username", None)
                username = (str(raw_uname).strip().lstrip("@") or None) if raw_uname else None
                participants_count = int(getattr(entity, "participants_count", 0) or 0)
                is_megagroup = bool(getattr(entity, "megagroup", False))
                is_gigagroup = bool(getattr(entity, "gigagroup", False))
                is_broadcast = bool(getattr(entity, "broadcast", False))
                is_chat_group = bool(is_group or is_megagroup or is_gigagroup)
                if is_chat_group:
                    kind = "public_group" if username else "private_group"
                elif is_broadcast:
                    kind = "public_channel" if username else "private_channel"
                else:
                    kind = "public_group" if username else "private_group"
                raw_dlg = getattr(dialog, "dialog", None)
                is_archived = bool(
                    default_archived
                    or getattr(dialog, "archived", False)
                    or (getattr(raw_dlg, "folder_id", 0) == 1)
                )
                items.append(
                    {
                        "peer_id": peer_id,
                        "title": title,
                        "username": username,
                        "participants_count": participants_count,
                        "kind": kind,
                        "archived": is_archived,
                    }
                )
        items.sort(
            key=lambda g: (
                -int(g.get("participants_count") or 0),
                str(g.get("title") or "").lower(),
            )
        )
        return items

    async def _dialog_filters(self, client) -> list:
        from telethon.tl.functions.messages import GetDialogFiltersRequest
        from telethon.tl.types import DialogFilterDefault

        result = await client(GetDialogFiltersRequest())
        filters = getattr(result, "filters", None)
        if filters is None and isinstance(result, (list, tuple)):
            filters = result
        items = []
        for item in filters or []:
            if isinstance(item, DialogFilterDefault) or not hasattr(item, "id"):
                continue
            items.append(item)
        return items

    async def _explicit_users(self, client, telegram_folder_id: int) -> list:
        # Pinned and included users only. GetParticipants is not called.
        from telethon.tl.types import User

        match = None
        for item in await self._dialog_filters(client):
            if int(item.id) == int(telegram_folder_id):
                match = item
                break
        if match is None:
            raise GatewayError("Папка не найдена")
        reason = _folder_block_reason(match)
        if reason:
            raise GatewayError(reason)
        peers = list(getattr(match, "pinned_peers", None) or [])
        peers.extend(getattr(match, "include_peers", None) or [])
        seen = set()
        people = []
        for peer in peers:
            if peer.__class__.__name__ not in ("InputPeerUser", "PeerUser"):
                continue
            user_id = int(peer.user_id)
            if user_id in seen:
                continue
            seen.add(user_id)
            try:
                entity = await client.get_entity(peer)
            except Exception:
                continue
            if not isinstance(entity, User) or _is_blocked_private_peer(
                getattr(entity, "id", None),
                getattr(entity, "username", None),
                is_self=bool(getattr(entity, "is_self", False)),
                is_bot=bool(getattr(entity, "bot", False)),
            ):
                continue
            people.append(
                {
                    "telegram_user_id": int(entity.id),
                    "username": getattr(entity, "username", None),
                    "name": _person_name(entity),
                    "peer_type": "user",
                }
            )
        return people

    async def resolve_phones(self, session_path: str, phones: list[str]) -> list[dict]:
        from telethon.tl.functions.contacts import DeleteContactsRequest, ImportContactsRequest
        from telethon.tl.types import InputPhoneContact

        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                contacts = [
                    InputPhoneContact(client_id=idx, phone=p, first_name=f"Contact{idx}", last_name="")
                    for idx, p in enumerate(phones, start=1)
                ]
                res = await client(ImportContactsRequest(contacts))
                users = getattr(res, "users", None) or []
                out = []
                for u in users:
                    phone_val = getattr(u, "phone", None)
                    norm_p = f"+{phone_val.lstrip('+')}" if phone_val else None
                    out.append(
                        {
                            "phone": norm_p,
                            "found": True,
                            "telegram_user_id": int(u.id),
                            "username": getattr(u, "username", None),
                            "name": _person_name(u) or getattr(u, "username", None) or (norm_p or ""),
                        }
                    )
                if users:
                    try:
                        await client(DeleteContactsRequest(id=users))
                    except Exception:
                        pass
                return out
            finally:
                if owned:
                    await self._close(session_path)

    async def get_participants(self, session_path: str, group_link: str, limit: int = 50) -> list[dict]:
        async with self._session_lock(session_path):
            client, owned = await self._open(session_path)
            try:
                entity = await client.get_entity(group_link)
                group_title = getattr(entity, "title", None) or str(group_link)
                users = await client.get_participants(entity, limit=min(int(limit or 50), 200))
                out = []
                for u in users or []:
                    if getattr(u, "bot", False):
                        continue
                    out.append(
                        {
                            "telegram_user_id": int(u.id),
                            "username": getattr(u, "username", None),
                            "name": _person_name(u) or getattr(u, "username", None) or f"User #{u.id}",
                            "bio": "",
                            "role": "member",
                            "is_premium": bool(getattr(u, "premium", False)),
                            "group_title": group_title,
                        }
                    )
                return out
            finally:
                if owned:
                    await self._close(session_path)


def _folder_row(item) -> dict:
    title = _filter_title(item) or f"Папка {int(item.id)}"
    return {
        "telegram_folder_id": int(item.id),
        "title": title,
        "blocked_reason": _folder_block_reason(item),
    }


class FakeGateway(TelegramGateway):
    def __init__(
        self,
        code="12345",
        password="secret",
        needs_password=False,
        dialogs=None,
        history=None,
        health=None,
        folders=None,
        profiles=None,
        phone_contacts=None,
        contact_requirements=None,
        recipient_safety=None,
        groups=None,
    ):
        self.code = code
        self.password = password
        self.needs_password = needs_password
        self.health = health
        self.profiles = {}
        for k, v in (profiles or {}).items():
            raw_k = str(k).strip()
            norm_k = raw_k.lstrip("@").lower() if not raw_k.lstrip("-").isdigit() else raw_k
            self.profiles[norm_k] = dict(v)
        self.phone_contacts = {}
        for pk, pv in (phone_contacts or {}).items():
            norm_pk = _normalize_phone_e164(pk) or str(pk).strip()
            if norm_pk:
                self.phone_contacts[norm_pk] = None if pv is None else dict(pv)
        self.contact_requirements = {}
        for rk, rv in (contact_requirements or {}).items():
            raw_rk = str(rk).strip()
            norm_rk = raw_rk.lstrip("@").lower() if not raw_rk.lstrip("-").isdigit() else raw_rk
            if norm_rk:
                self.contact_requirements[norm_rk] = dict(rv) if isinstance(rv, dict) else {"kind": "unknown", "stars_amount": 0}
        self.recipient_safety = {}
        for sk, sv in (recipient_safety or {}).items():
            raw_sk = str(sk).strip()
            norm_sk = raw_sk.lstrip("@").lower() if not raw_sk.lstrip("-").isdigit() else raw_sk
            if norm_sk:
                self.recipient_safety[norm_sk] = dict(sv) if isinstance(sv, dict) else sv
        self.dialogs = [dict(item) for item in (dialogs or [])]
        self.groups = [dict(item) for item in (groups or [])]
        self.folders = []
        for item in folders or []:
            self.folders.append(
                {
                    "telegram_folder_id": item.get("telegram_folder_id"),
                    "title": item.get("title") or "",
                    "blocked_reason": item.get("blocked_reason"),
                    "peers": [dict(peer) for peer in (item.get("peers") or [])],
                }
            )
        self.history = {}
        for peer, rows in (history or {}).items():
            self.history[int(peer)] = [dict(row) for row in rows]
        self._pending = {}
        self.sent = []
        self._message_seq = 0
        self._lock = threading.Lock()
        self._listeners = {}
        self._read_listeners = {}
        self._outgoing_listeners = {}
        self._backlog = {}
        self._read_backlog = {}
        self._outgoing_backlog = {}
        self.read_acks = []
        self.reactions = []
        self.reaction_state = {}
        self.forwarded = []
        self.deleted = []
        self.pinned = []
        self.pinned_state = {}
        self.typing_actions = []
        self._loop = None

    @staticmethod
    async def _invoke_cb(listener, item: dict) -> None:
        res = listener(item)
        if asyncio.iscoroutine(res):
            await res

    def _dispatch_cb(self, listener, loop, item: dict) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            loop.create_task(self._invoke_cb(listener, item))
            return
        asyncio.run_coroutine_threadsafe(self._invoke_cb(listener, item), loop).result(timeout=5)

    def push_private(self, session_path: str, message: dict) -> None:
        """Queue one incoming private message. Groups and channels are ignored."""
        if not _private_incoming(message):
            return
        item = dict(message)
        with self._lock:
            listener = self._listeners.get(session_path)
            loop = self._loop
            if listener is None or loop is None:
                self._backlog.setdefault(session_path, []).append(item)
                return
        self._dispatch_cb(listener, loop, item)

    def push_outgoing(self, session_path: str, message: dict) -> None:
        """Queue or deliver one outgoing private message."""
        if not _private_outgoing(message):
            return
        item = dict(message)
        with self._lock:
            listener = self._outgoing_listeners.get(session_path)
            loop = self._loop
            if listener is None or loop is None:
                self._outgoing_backlog.setdefault(session_path, []).append(item)
                return
        self._dispatch_cb(listener, loop, item)

    def push_read_outbox(self, session_path: str, peer_id: int, max_id: int) -> None:
        item = {"telegram_user_id": int(peer_id), "read_outbox_max_id": int(max_id)}
        with self._lock:
            listener = self._read_listeners.get(session_path)
            loop = self._loop
            if listener is None or loop is None:
                self._read_backlog.setdefault(session_path, []).append(item)
                return
        self._dispatch_cb(listener, loop, item)

    def push_read_inbox(self, session_path: str, peer_id: int, max_id: int) -> None:
        item = {
            "telegram_user_id": int(peer_id),
            "read_inbox_max_id": int(max_id),
            "unread_count": 0,
        }
        with self._lock:
            listener = self._read_listeners.get(session_path)
            loop = self._loop
            if listener is None or loop is None:
                self._read_backlog.setdefault(session_path, []).append(item)
                return
        self._dispatch_cb(listener, loop, item)

    async def mark_dialog_read(
        self, session_path: str, peer_id: int, max_id: int | None = None
    ) -> bool:
        try:
            target = int(peer_id)
        except (TypeError, ValueError):
            return False
        if target <= 0:
            return False
        self.read_acks.append(
            {
                "session_path": session_path,
                "peer_id": target,
                "max_id": int(max_id) if max_id is not None else None,
            }
        )
        for item in self.dialogs:
            if isinstance(item, dict) and item.get("telegram_user_id") == target:
                item["unread_count"] = 0
                if max_id is not None:
                    item["read_inbox_max_id"] = max(
                        int(item.get("read_inbox_max_id") or 0), int(max_id)
                    )
        return True

    async def watch_private(
        self, session_path: str, on_message, on_read=None, on_outgoing=None
    ) -> None:
        self._loop = asyncio.get_running_loop()
        with self._lock:
            self._listeners[session_path] = on_message
            if on_read is not None:
                self._read_listeners[session_path] = on_read
            if on_outgoing is not None:
                self._outgoing_listeners[session_path] = on_outgoing
            batch = self._backlog.pop(session_path, [])
            read_batch = self._read_backlog.pop(session_path, []) if on_read is not None else []
            out_batch = self._outgoing_backlog.pop(session_path, []) if on_outgoing is not None else []
        try:
            for item in batch:
                await on_message(dict(item))
            if on_read is not None:
                for r_item in read_batch:
                    res = on_read(dict(r_item))
                    if asyncio.iscoroutine(res):
                        await res
            if on_outgoing is not None:
                for o_item in out_batch:
                    res = on_outgoing(dict(o_item))
                    if asyncio.iscoroutine(res):
                        await res
            listening_event(self, session_path).set()
            await asyncio.Future()
        finally:
            with self._lock:
                if self._listeners.get(session_path) is on_message:
                    self._listeners.pop(session_path, None)
                if on_read is not None and self._read_listeners.get(session_path) is on_read:
                    self._read_listeners.pop(session_path, None)
                if (
                    on_outgoing is not None
                    and self._outgoing_listeners.get(session_path) is on_outgoing
                ):
                    self._outgoing_listeners.pop(session_path, None)

    async def session_health(self, session_path: str) -> dict:
        forced = self.health
        if forced in SESSION_HEALTH:
            if forced == "active":
                return {"health": "active", "last_error": None}
            text = {
                "offline": "Нет связи",
                "unauthorized": "Сессия недействительна",
                "banned": "Аккаунт заблокирован",
                "frozen": "Аккаунт заморожен",
            }[forced]
            return {"health": forced, "last_error": text}
        pending = self._pending.get(session_path) or {}
        if pending.get("state") == "connected":
            return {"health": "active", "last_error": None}
        return {"health": "unauthorized", "last_error": "Сессия не авторизована"}

    async def probe_spambot(
        self, session_path: str, *, now_utc: datetime | None = None
    ) -> dict:
        starts = getattr(self, "spambot_starts", None)
        if starts is None:
            self.spambot_starts = []
            starts = self.spambot_starts
        replies = getattr(self, "spambot_replies", None) or {}
        default_free = (
            "Good news, no limits are currently applied to your account. You’re free as a bird!"
        )

        def _next_fake_reply() -> str:
            call_idx = sum(1 for s in starts if s == session_path)
            starts.append(session_path)
            raw_cfg = replies.get(session_path, replies.get("*", default_free))
            if isinstance(raw_cfg, (list, tuple)):
                if not raw_cfg:
                    return ""
                chosen = raw_cfg[min(call_idx, len(raw_cfg) - 1)]
                return str(chosen or "").strip()
            return str(raw_cfg or "").strip()

        reply1 = _next_fake_reply()
        d1 = parse_spambot_details(reply1, now_utc=now_utc)
        if d1["is_expired_limit"]:
            reply2 = _next_fake_reply()
            d2 = parse_spambot_details(reply2, now_utc=now_utc)
            if d2["limited"] is None:
                return {
                    "ok": False,
                    "limited": True,
                    "expired_limit_cleared": False,
                    "limited_until_utc": d1["limited_until_utc"],
                    "is_expired_limit": False,
                    "reply_text": reply2 or reply1,
                }
            if d2["limited"] is True:
                return {
                    "ok": True,
                    "limited": True,
                    "expired_limit_cleared": False,
                    "limited_until_utc": d2["limited_until_utc"],
                    "is_expired_limit": False,
                    "reply_text": reply2,
                }
            return {
                "ok": True,
                "limited": False,
                "expired_limit_cleared": True,
                "limited_until_utc": d2["limited_until_utc"] or d1["limited_until_utc"],
                "is_expired_limit": True,
                "reply_text": reply2,
            }
        return {
            "ok": bool(reply1),
            "limited": d1["limited"],
            "expired_limit_cleared": False,
            "limited_until_utc": d1["limited_until_utc"],
            "is_expired_limit": False,
            "reply_text": reply1,
        }

    async def request_code(self, phone: str, session_path: str) -> str:
        phone_code_hash = "hash-" + phone
        self._pending[session_path] = {
            "phone": phone,
            "hash": phone_code_hash,
            "state": "pending_code",
        }
        return phone_code_hash

    async def confirm_code(
        self, phone: str, code: str, phone_code_hash: str, session_path: str
    ) -> dict:
        pending = self._pending.get(session_path)
        if (
            pending is None
            or pending.get("phone") != phone
            or pending.get("hash") != phone_code_hash
            or code != self.code
        ):
            raise GatewayError("Неверный код")
        if self.needs_password:
            pending["state"] = "pending_password"
            return {"status": "pending_password"}
        pending["state"] = "connected"
        return {
            "status": "connected",
            "telegram_user_id": 1001,
            "telegram_username": "operator",
            "telegram_name": "Оператор",
        }

    async def confirm_password(self, password: str, session_path: str) -> dict:
        pending = self._pending.get(session_path)
        if pending is None or pending.get("state") != "pending_password":
            raise GatewayError("Пароль сейчас не ожидается")
        if password != self.password:
            raise GatewayError("Неверный пароль")
        pending["state"] = "connected"
        return {
            "status": "connected",
            "telegram_user_id": 1001,
            "telegram_username": "operator",
            "telegram_name": "Оператор",
        }

    async def load_inbox(self, session_path: str, limit: int = 30) -> list:
        cap = _inbox_limit(limit)
        found = []
        for item in self.dialogs:
            if not isinstance(item, dict) or item.get("is_group"):
                continue
            if (item.get("peer_type") or "user") != "user":
                continue
            peer_id = item.get("telegram_user_id")
            if peer_id is None:
                continue
            row = {
                "telegram_user_id": int(peer_id),
                "username": item.get("username"),
                "name": item.get("name") or "",
                "peer_type": "user",
            }
            if "unread_count" in item and item.get("unread_count") is not None:
                row["unread_count"] = max(0, int(item["unread_count"]))
            if item.get("last_message_preview") is not None:
                row["last_message_preview"] = str(item["last_message_preview"])[:120]
            if item.get("last_message_at") is not None:
                row["last_message_at"] = str(item["last_message_at"])
            if "last_from_peer" in item and item.get("last_from_peer") is not None:
                row["last_from_peer"] = 1 if item.get("last_from_peer") else 0
            if "read_inbox_max_id" in item and item.get("read_inbox_max_id") is not None:
                row["read_inbox_max_id"] = max(0, int(item["read_inbox_max_id"]))
            if "read_outbox_max_id" in item and item.get("read_outbox_max_id") is not None:
                row["read_outbox_max_id"] = max(0, int(item["read_outbox_max_id"]))
            found.append(row)
            if len(found) >= cap:
                break
        return found

    async def search_dialogs(self, session_path: str, query: str, limit: int = 30) -> list:
        q = (query or "").strip()
        if q.startswith("@"):
            username = q[1:].casefold()
            matched = [
                dict(item)
                for item in self.dialogs
                if (item.get("username") or "").casefold() == username
            ]
            return matched[:limit]
        needle = q.casefold()
        matched = []
        for item in self.dialogs:
            blob = " ".join(
                (
                    str(item.get("name") or ""),
                    str(item.get("username") or ""),
                    str(item.get("telegram_user_id") or ""),
                )
            ).casefold()
            if needle and needle not in blob:
                continue
            matched.append(dict(item))
            if len(matched) >= limit:
                break
        return matched

    @staticmethod
    def _peer_key(peer_id):
        if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit():
            return int(peer_id)
        return str(peer_id).strip()

    async def get_requirements_to_contact(
        self, session_path: str, usernames_or_peers: list[str]
    ) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for raw_peer in (usernames_or_peers or []):
            key = str(raw_peer)
            raw_s = key.strip()
            norm = raw_s.lstrip("@").lower() if not raw_s.lstrip("-").isdigit() else raw_s
            if norm in self.contact_requirements:
                cfg = dict(self.contact_requirements[norm])
                out[key] = {
                    "kind": str(cfg.get("kind") or "unknown"),
                    "stars_amount": max(0, int(cfg.get("stars_amount") or 0)),
                    **({"error_tag": cfg["error_tag"]} if cfg.get("error_tag") else {}),
                }
            elif norm in self.profiles or any(
                (str(d.get("username") or "").strip().lstrip("@").lower() == norm)
                or (d.get("telegram_user_id") is not None and str(d.get("telegram_user_id")) == norm)
                for d in self.dialogs
            ):
                out[key] = {"kind": "free", "stars_amount": 0}
            else:
                out[key] = {"kind": "unknown", "stars_amount": 0}
        return out

    async def send_message(
        self,
        session_path: str,
        peer_id,
        text: str,
        reply_to=None,
        image_path: str | None = None,
        schedule_date=None,
    ) -> dict:
        from app.tg_outreach_guards import is_private_human_tg_target

        body = (text or "").strip()
        clean_img = (image_path or "").strip() or None
        if not body and not clean_img:
            raise GatewayError("Напишите сообщение")
        parsed_schedule = _parse_schedule_date(schedule_date)
        schedule_label = _format_schedule_date_label(parsed_schedule)
        peer_key = self._peer_key(peer_id)
        static_meta = (
            {"peer_id": peer_key}
            if isinstance(peer_key, int)
            else {"username": str(peer_key)}
        )
        ok_static, _ = is_private_human_tg_target(static_meta)
        if not ok_static:
            raise GatewayError(
                "blocked_non_private_chat",
                error="blocked_non_private_chat",
                error_tag="blocked_non_private_chat",
            )
        norm_lookup = (
            str(peer_key)
            if isinstance(peer_key, int)
            else str(peer_key).strip().lstrip("@").lower()
        )
        matched_meta = self.profiles.get(norm_lookup)
        if matched_meta is None:
            for dlg in self.dialogs:
                if (isinstance(peer_key, int) and dlg.get("telegram_user_id") == peer_key) or (
                    not isinstance(peer_key, int)
                    and str(dlg.get("username") or "").strip().lstrip("@").lower() == norm_lookup
                ):
                    matched_meta = dlg
                    break
        if matched_meta is not None:
            ok_meta, _ = is_private_human_tg_target(matched_meta)
            if not ok_meta:
                raise GatewayError(
                    "blocked_non_private_chat",
                    error="blocked_non_private_chat",
                    error_tag="blocked_non_private_chat",
                )
        self._message_seq += 1
        used = {
            int(row.get("telegram_message_id") or 0)
            for row in self.history.get(peer_key, [])
        }
        while self._message_seq in used:
            self._message_seq += 1
        self.sent.append(
            {
                "peer_id": peer_key,
                "text": body,
                "image_url": clean_img,
                "image_path": clean_img,
                "reply_to": reply_to,
                "session_path": session_path,
                "schedule_date": schedule_label,
            }
        )
        record = {
            "telegram_message_id": self._message_seq,
            "text": body,
            "image_url": clean_img,
            "sent_at": utc_now(),
            "direction": "out",
            "reply_to_telegram_message_id": int(reply_to) if reply_to else None,
            "schedule_date": schedule_label,
        }
        self.history.setdefault(peer_key, []).append(dict(record))
        return record

    async def send_message_by_phone(
        self,
        session_path: str,
        phone: str,
        text: str,
        *,
        first_name: str = "",
        image_path: str | None = None,
        allow_import_contacts: bool = True,
    ) -> dict:
        if not allow_import_contacts:
            raise GatewayError(
                "import_contacts_blocked_non_disposable",
                error="import_contacts_blocked_non_disposable",
                error_tag="import_contacts_blocked_non_disposable",
            )
        body, e164, clean_img, contact_first = _validate_phone_send_inputs(
            phone, text, first_name=first_name, image_path=image_path
        )

        resolved_uid: int | None = None
        resolved_username: str | None = None
        if e164 in self.phone_contacts:
            entry = self.phone_contacts[e164]
            if (
                entry is None
                or entry.get("bot")
                or entry.get("deleted")
                or entry.get("found") is False
            ):
                raise GatewayError(f"Номер {e164} не найден в Telegram")
            if entry.get("telegram_user_id") is not None:
                resolved_uid = int(entry["telegram_user_id"])
            raw_un = str(entry.get("username") or "").strip().lstrip("@")
            resolved_username = raw_un or None
        else:
            for dlg in self.dialogs:
                if _normalize_phone_e164(dlg.get("phone")) == e164:
                    if dlg.get("telegram_user_id") is not None:
                        resolved_uid = int(dlg["telegram_user_id"])
                    raw_un = str(dlg.get("username") or "").strip().lstrip("@")
                    resolved_username = raw_un or None
                    break
        if resolved_uid is None:
            for k in (e164, e164.lstrip("+")):
                if k in self.profiles:
                    prof = self.profiles[k]
                    if prof.get("telegram_user_id") is not None:
                        resolved_uid = int(prof["telegram_user_id"])
                    raw_un = str(prof.get("username") or "").strip().lstrip("@")
                    resolved_username = raw_un or None
                    break
        if resolved_uid is None:
            digits = re.sub(r"\D", "", e164)
            resolved_uid = 1000000 + int(digits[-7:])

        self._message_seq += 1
        used = {
            int(row.get("telegram_message_id") or 0)
            for row in self.history.get(resolved_uid, [])
        }
        while self._message_seq in used:
            self._message_seq += 1
        sent_at = utc_now()
        self.sent.append(
            {
                "peer_id": resolved_uid,
                "telegram_user_id": resolved_uid,
                "username": resolved_username,
                "phone": e164,
                "first_name": contact_first,
                "text": body,
                "image_url": clean_img,
                "image_path": clean_img,
                "session_path": session_path,
                "via": "send_message_by_phone",
            }
        )
        history_rec = {
            "telegram_message_id": self._message_seq,
            "text": body,
            "image_url": clean_img,
            "sent_at": sent_at,
            "direction": "out",
            "reply_to_telegram_message_id": None,
        }
        self.history.setdefault(resolved_uid, []).append(dict(history_rec))
        return {
            "telegram_message_id": self._message_seq,
            "telegram_user_id": resolved_uid,
            "username": resolved_username,
            "text": body,
            "sent_at": sent_at,
            "direction": "out",
        }

    async def edit_message(
        self, session_path: str, peer_id, telegram_message_id: int, text: str
    ) -> dict:
        body = (text or "").strip()
        if not body:
            raise GatewayError("Напишите сообщение")
        peer_key = (
            int(peer_id)
            if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
            else str(peer_id).strip()
        )
        edited_at = utc_now()
        target_mid = int(telegram_message_id)
        for row in self.history.get(peer_key, []):
            if int(row.get("telegram_message_id") or 0) == target_mid:
                row["text"] = body
                row["edited_at"] = edited_at
                row["formatted_html"] = render_formatted_html(body, None)
        return {
            "telegram_message_id": target_mid,
            "text": body,
            "edited_at": edited_at,
        }

    async def send_media_message(
        self,
        session_path: str,
        peer_id,
        file_path: str,
        *,
        media_type: str = "document",
        caption: str = "",
        reply_to=None,
        duration: int | None = None,
        schedule_date=None,
    ) -> dict:
        clean_path = str(file_path or "").strip()
        if not clean_path:
            raise GatewayError("Выберите файл для отправки")
        body = (caption or "").strip()
        parsed_schedule = _parse_schedule_date(schedule_date)
        schedule_label = _format_schedule_date_label(parsed_schedule)
        peer_key = self._peer_key(peer_id)
        self._message_seq += 1
        used = {
            int(row.get("telegram_message_id") or 0)
            for row in self.history.get(peer_key, [])
        }
        while self._message_seq in used:
            self._message_seq += 1
        sent_at = utc_now()
        record = {
            "telegram_message_id": self._message_seq,
            "text": body,
            "media_type": media_type,
            "media_duration": duration,
            "file_path": clean_path,
            "sent_at": sent_at,
            "direction": "out",
            "reply_to_telegram_message_id": int(reply_to) if reply_to else None,
            "schedule_date": schedule_label,
        }
        self.sent.append(
            {
                "peer_id": peer_key,
                "text": body,
                "media_type": media_type,
                "media_duration": duration,
                "file_path": clean_path,
                "reply_to": reply_to,
                "session_path": session_path,
                "schedule_date": schedule_label,
            }
        )
        self.history.setdefault(peer_key, []).append(dict(record))
        return record

    async def send_reaction(
        self, session_path: str, peer_id, msg_id: int, emoji: str | None
    ) -> dict:
        peer_key = self._peer_key(peer_id)
        target_mid = int(msg_id)
        clean_emoji = str(emoji).strip() if emoji and str(emoji).strip() else None
        self.reaction_state[(peer_key, target_mid)] = clean_emoji
        self.reactions.append(
            {
                "session_path": session_path,
                "peer_id": peer_key,
                "msg_id": target_mid,
                "emoji": clean_emoji,
            }
        )
        for row in self.history.get(peer_key, []):
            if int(row.get("telegram_message_id") or 0) == target_mid:
                if clean_emoji:
                    row["reactions"] = [{"emoji": clean_emoji, "count": 1, "me": True}]
                else:
                    row["reactions"] = []
                break
        return {
            "peer_id": peer_key,
            "telegram_message_id": target_mid,
            "emoji": clean_emoji,
            "ok": True,
        }

    async def forward_message(
        self, session_path: str, from_peer_id, msg_id: int, to_peer_id
    ) -> dict:
        from_key = self._peer_key(from_peer_id)
        to_key = self._peer_key(to_peer_id)
        source_mid = int(msg_id)
        source_row = None
        for row in self.history.get(from_key, []):
            if int(row.get("telegram_message_id") or 0) == source_mid:
                source_row = row
                break
        self._message_seq += 1
        used = {
            int(row.get("telegram_message_id") or 0)
            for row in self.history.get(to_key, [])
        }
        while self._message_seq in used:
            self._message_seq += 1
        sent_at = utc_now()
        copied_text = (source_row.get("text") if source_row else "") or ""
        record = {
            "telegram_message_id": self._message_seq,
            "text": copied_text,
            "media_type": source_row.get("media_type") if source_row else None,
            "media_mime": source_row.get("media_mime") if source_row else None,
            "media_filename": source_row.get("media_filename") if source_row else None,
            "media_duration": source_row.get("media_duration") if source_row else None,
            "file_path": source_row.get("file_path") if source_row else None,
            "forwarded_from": from_key,
            "sent_at": sent_at,
            "direction": "out",
        }
        self.history.setdefault(to_key, []).append(dict(record))
        self.forwarded.append(
            {
                "session_path": session_path,
                "from_peer_id": from_key,
                "to_peer_id": to_key,
                "source_message_id": source_mid,
                "telegram_message_id": self._message_seq,
            }
        )
        return {
            "telegram_message_id": self._message_seq,
            "from_peer_id": from_key,
            "to_peer_id": to_key,
            "source_message_id": source_mid,
            "text": copied_text,
            "sent_at": sent_at,
            "direction": "out",
            "ok": True,
        }

    async def delete_message(
        self, session_path: str, peer_id, msg_id: int, revoke: bool = True
    ) -> dict:
        peer_key = self._peer_key(peer_id)
        target_mid = int(msg_id)
        self.deleted.append(
            {
                "session_path": session_path,
                "peer_id": peer_key,
                "msg_id": target_mid,
                "revoke": bool(revoke),
            }
        )
        if peer_key in self.history:
            self.history[peer_key] = [
                row
                for row in self.history[peer_key]
                if int(row.get("telegram_message_id") or 0) != target_mid
            ]
        return {
            "peer_id": peer_key,
            "telegram_message_id": target_mid,
            "revoke": bool(revoke),
            "deleted": True,
            "ok": True,
        }

    async def pin_message(
        self, session_path: str, peer_id, msg_id: int, unpin: bool = False
    ) -> dict:
        peer_key = self._peer_key(peer_id)
        target_mid = int(msg_id)
        is_pinned = not bool(unpin)
        self.pinned_state[(peer_key, target_mid)] = is_pinned
        self.pinned.append(
            {
                "session_path": session_path,
                "peer_id": peer_key,
                "msg_id": target_mid,
                "unpin": bool(unpin),
                "is_pinned": is_pinned,
            }
        )
        for row in self.history.get(peer_key, []):
            if int(row.get("telegram_message_id") or 0) == target_mid:
                row["is_pinned"] = is_pinned
                break
        return {
            "peer_id": peer_key,
            "telegram_message_id": target_mid,
            "unpin": bool(unpin),
            "is_pinned": is_pinned,
            "ok": True,
        }

    async def send_typing_action(
        self, session_path: str, peer_id, action: str = "typing"
    ) -> dict:
        clean_action = str(action or "typing").strip().lower()
        if clean_action not in ("typing", "record_audio", "record_round", "cancel"):
            raise GatewayError(f"Неподдерживаемое действие набора: {action}")
        peer_key = self._peer_key(peer_id)
        self.typing_actions.append(
            {
                "session_path": session_path,
                "peer_id": peer_key,
                "action": clean_action,
            }
        )
        return {
            "peer_id": peer_key,
            "action": clean_action,
            "ok": True,
        }

    async def download_message_media(
        self, session_path: str, peer_id, telegram_message_id: int, dest_path: str
    ) -> dict | None:
        peer_key = (
            int(peer_id)
            if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
            else str(peer_id).strip()
        )
        target_mid = int(telegram_message_id)
        matched = None
        for row in self.history.get(peer_key, []):
            if int(row.get("telegram_message_id") or 0) == target_mid:
                matched = row
                break
        if matched is None:
            return None
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = matched.get("file_path")
        if src and Path(str(src)).exists():
            shutil.copyfile(str(src), str(dest))
        else:
            dest.write_bytes(b"fake-media-bytes")
        return {
            "file_path": str(dest),
            "media_type": matched.get("media_type") or "document",
            "media_mime": matched.get("media_mime"),
            "media_filename": matched.get("media_filename") or dest.name,
            "media_duration": matched.get("media_duration"),
        }

    async def download_profile_photo(
        self, session_path: str, peer_id: int | str, dest_path: str
    ) -> str | None:
        return None

    async def fetch_peer_profile(
        self,
        session_path: str,
        peer_id: int | str,
        *,
        username: str | None = None,
    ) -> dict | None:
        keys = [str(peer_id)]
        if username:
            keys.append(str(username).strip().lstrip("@").lower())
        for k in keys:
            if k in self.profiles:
                return dict(self.profiles[k])
        return None

    async def inspect_recipient_safety(
        self,
        session_path: str,
        target,
        *,
        max_inactive_days: int = 30,
    ) -> dict[str, Any]:
        del session_path
        raw_s = str(target or "").strip() if target is not None else ""
        norm = raw_s.lstrip("@").lower() if raw_s and not raw_s.lstrip("-").isdigit() else raw_s
        norm_map: dict[str, Any] = {}
        for rk, rv in (self.recipient_safety or {}).items():
            k_str = str(rk).strip()
            k_norm = k_str.lstrip("@").lower() if k_str and not k_str.lstrip("-").isdigit() else k_str
            norm_map[k_norm] = rv

        cfg = norm_map.get(norm)
        if cfg is None and raw_s:
            cfg = norm_map.get(raw_s)
        if cfg is not None:
            if isinstance(cfg, Mapping) and "safe" in cfg:
                return {
                    "safe": bool(cfg.get("safe", True)),
                    "bucket": str(cfg.get("bucket") or ("unknown" if cfg.get("safe", True) else "skipped")),
                    "skip_reason": str(cfg.get("skip_reason") or ""),
                    "priority": int(cfg.get("priority") if cfg.get("priority") is not None else (50 if cfg.get("safe", True) else 0)),
                    "last_seen_days": cfg.get("last_seen_days"),
                    "common_chats_count": int(cfg.get("common_chats_count") or 0),
                    "has_personal_channel": bool(cfg.get("has_personal_channel") or cfg.get("personal_channel")),
                }
            return classify_tg_user_safety(
                cfg,
                full_user=cfg.get("full_user") if isinstance(cfg, Mapping) else None,
                max_inactive_days=max_inactive_days,
            )

        prof = self.profiles.get(norm)
        if prof is not None and (
            "status" in prof
            or any(bool(prof.get(flag)) for flag in ("deleted", "bot", "is_bot", "scam", "is_scam", "fake", "is_fake", "restricted"))
        ):
            return classify_tg_user_safety(prof, full_user=prof, max_inactive_days=max_inactive_days)

        for dlg in self.dialogs:
            d_uname = str(dlg.get("username") or "").strip().lstrip("@").lower()
            d_uid = str(dlg.get("telegram_user_id")) if dlg.get("telegram_user_id") is not None else ""
            if norm and norm in (d_uname, d_uid):
                if (
                    "status" in dlg
                    or any(bool(dlg.get(flag)) for flag in ("deleted", "bot", "is_bot", "scam", "is_scam", "fake", "is_fake", "restricted"))
                ):
                    return classify_tg_user_safety(dlg, full_user=dlg, max_inactive_days=max_inactive_days)
                break

        return {
            "safe": True,
            "bucket": "unknown",
            "skip_reason": "",
            "priority": 50,
            "last_seen_days": None,
            "common_chats_count": 0,
            "has_personal_channel": False,
        }

    async def fetch_messages(self, session_path: str, peer_id, limit: int = 50) -> list:
        cap = _history_limit(limit)
        peer_key = (
            int(peer_id)
            if isinstance(peer_id, int) or str(peer_id).lstrip("-").isdigit()
            else str(peer_id).strip()
        )
        rows = self.history.get(peer_key, [])
        return [dict(row) for row in rows[-cap:]]

    async def list_folders(self, session_path: str) -> list:
        rows = []
        for item in self.folders:
            rows.append(
                {
                    "telegram_folder_id": int(item["telegram_folder_id"]),
                    "title": item.get("title") or "",
                    "blocked_reason": item.get("blocked_reason"),
                }
            )
        return rows

    async def folder_peers(self, session_path: str, telegram_folder_id: int) -> list:
        wanted = int(telegram_folder_id)
        match = None
        for item in self.folders:
            if int(item["telegram_folder_id"]) == wanted:
                match = item
                break
        if match is None:
            raise GatewayError("Папка не найдена")
        if match.get("blocked_reason"):
            raise GatewayError(str(match["blocked_reason"]))
        people = []
        for peer in match.get("peers") or []:
            if not _folder_person(peer):
                continue
            people.append(
                {
                    "telegram_user_id": int(peer["telegram_user_id"]),
                    "username": peer.get("username"),
                    "name": peer.get("name") or "",
                    "peer_type": "user",
                }
            )
        return people

    async def list_groups(self, session_path: str, limit: int = 0) -> list[dict]:
        cap = None if limit is None or int(limit) <= 0 else max(1, min(int(limit), 5000))
        source = self.groups if self.groups else [
            item
            for item in self.dialogs
            if isinstance(item, dict)
            and not item.get("is_user")
            and (item.get("peer_type") or "user") != "user"
        ]
        rows: list[dict] = []
        for item in source:
            if not isinstance(item, dict) or item.get("is_user"):
                continue
            if (item.get("peer_type") or "") == "user":
                continue
            raw_uname = item.get("username")
            username = (str(raw_uname).strip().lstrip("@") or None) if raw_uname else None
            kind = str(item.get("kind") or "").strip()
            if not kind:
                kind = "public_group" if username else "private_group"
            rows.append(
                {
                    "peer_id": int(item.get("peer_id") or 0),
                    "title": str(item.get("title") or "").strip(),
                    "username": username,
                    "participants_count": int(item.get("participants_count") or 0),
                    "kind": kind,
                    "archived": bool(item.get("archived", False)),
                }
            )
        rows.sort(
            key=lambda g: (
                -int(g.get("participants_count") or 0),
                str(g.get("title") or "").lower(),
            )
        )
        return rows if cap is None else rows[:cap]


def _folder_person(peer) -> bool:
    if not isinstance(peer, dict) or peer.get("is_group"):
        return False
    if (peer.get("peer_type") or "user") != "user":
        return False
    return peer.get("telegram_user_id") is not None


InMemoryTelegramGateway = FakeGateway
