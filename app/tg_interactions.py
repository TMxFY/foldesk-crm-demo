from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db import _ensure_column, as_dict, clean_tg_username, utc_now
from app.events import record_lead_event

_DEFAULT_MEDIA_SNIPPETS = (
    (
        "/videos-macro",
        "Отправить пакет видосов",
        "Отправляю подборку примеров UGC-роликов SoftUGC под вашу нишу — посмотрите, как заходят форматы и подача.",
        [],
        {"set_video_status": "videos_sent", "snooze_hours": 24},
    ),
    (
        "/cases",
        "Кейсы SoftUGC",
        "Вот наши свежие кейсы по UGC-креативам и перформансу: @gutz156 и @kurilozakutilo — стабильно держим высокий ROAS на потоке видео.",
        [],
        None,
    ),
    (
        "/pricing",
        "Прайс и пакеты SoftUGC",
        "По стоимости в SoftUGC: тестовый пакет стартует от 15 UGC-роликов под ключ (сценарии, криэйторы, монтаж и хуки). Подберём оптимальный объём под ваш бюджет.",
        [],
        None,
    ),
    (
        "/call",
        "Быстрый созвон",
        "Давайте созвонимся на 15 минут в удобное время — разберём ваш продукт и покажем релевантные форматы SoftUGC.",
        [],
        None,
    ),
)

_MENTION_RE = re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9_])@([A-Za-zА-Яа-яЁё0-9_.-]{2,40})")
_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_TG_LINK_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/[A-Za-z0-9_/+]+", re.IGNORECASE)


def _parse_iso_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    norm = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_readonly_sqlite(conn: sqlite3.Connection) -> bool:
    if getattr(conn, "_is_readonly_conn", False):
        return True
    try:
        row = conn.execute("PRAGMA query_only").fetchone()
        if row and int(row[0] or 0):
            return True
    except sqlite3.Error:
        return False
    return False


def _ensure_v7_schema(conn: sqlite3.Connection) -> None:
    if getattr(conn, "_v7_schema_ready", False):
        return
    if _is_readonly_sqlite(conn):
        if getattr(conn, "_is_readonly_conn", False):
            try:
                conn._v7_schema_ready = True  # type: ignore[attr-defined]
            except Exception:
                pass
        return
    was_in_tx = bool(getattr(conn, "in_transaction", False))
    try:
        _ensure_column(conn, "leads", "video_status", "TEXT DEFAULT 'none'")
        _ensure_column(conn, "leads", "videos_sent_at", "TEXT")
        _ensure_column(conn, "leads", "who_is_summary", "TEXT")
        _ensure_column(conn, "leads", "snooze_until", "TEXT")
        _ensure_column(conn, "leads", "snooze_cancel_on_reply", "INTEGER DEFAULT 1")

        _ensure_column(conn, "messages", "transcript_text", "TEXT")
        _ensure_column(conn, "messages", "transcript_status", "TEXT")
        _ensure_column(conn, "messages", "transcript_engine", "TEXT")
        _ensure_column(conn, "messages", "reactions_json", "TEXT")
        _ensure_column(conn, "messages", "deleted_at", "TEXT")
        _ensure_column(conn, "messages", "deleted_by", "TEXT")
        _ensure_column(conn, "messages", "is_pinned", "INTEGER DEFAULT 0")

        _ensure_column(conn, "dialogs", "is_pinned_chat", "INTEGER DEFAULT 0")
        _ensure_column(conn, "dialogs", "archived", "INTEGER DEFAULT 0")

        existing_tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('internal_notes','media_snippets','notifications','dialog_presence')"
            ).fetchall()
        }
        if len(existing_tables) < 4:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS internal_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dialog_id INTEGER NOT NULL,
                    lead_id INTEGER,
                    author_user TEXT NOT NULL,
                    body TEXT NOT NULL,
                    mentions_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_internal_notes_dialog
                    ON internal_notes(dialog_id, created_at);

                CREATE TABLE IF NOT EXISTS media_snippets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    shortcut TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    attachments_json TEXT,
                    macro_actions_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_target TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    dialog_id INTEGER,
                    lead_id INTEGER,
                    title TEXT NOT NULL,
                    body TEXT,
                    read_at TEXT,
                    tg_sent_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_notifications_target_read
                    ON notifications(user_target, read_at, created_at);

                CREATE TABLE IF NOT EXISTS dialog_presence (
                    dialog_id INTEGER PRIMARY KEY,
                    user_name TEXT NOT NULL,
                    action TEXT NOT NULL DEFAULT 'viewing',
                    updated_at TEXT NOT NULL
                );
                """
            )

        has_snippets = conn.execute("SELECT 1 FROM media_snippets LIMIT 1").fetchone()
        if has_snippets is None:
            now = utc_now()
            for shortcut, title, body, attachments, macro_actions in _DEFAULT_MEDIA_SNIPPETS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO media_snippets
                        (shortcut, title, body, attachments_json, macro_actions_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        shortcut,
                        title,
                        body,
                        json.dumps(attachments, ensure_ascii=False),
                        json.dumps(macro_actions, ensure_ascii=False) if macro_actions is not None else None,
                        now,
                    ),
                )
        if not was_in_tx and conn.in_transaction:
            conn.commit()
        try:
            conn._v7_schema_ready = True  # type: ignore[attr-defined]
        except Exception:
            pass
    except sqlite3.OperationalError as exc:
        if "readonly" in str(exc).lower():
            return
        raise


def _find_dialog_message(conn: sqlite3.Connection, dialog_id: int, msg_id: int) -> sqlite3.Row:
    did = int(dialog_id)
    mid = int(msg_id)
    row = conn.execute(
        "SELECT * FROM messages WHERE dialog_id = ? AND telegram_message_id = ? LIMIT 1",
        (did, mid),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM messages WHERE dialog_id = ? AND id = ? LIMIT 1",
            (did, mid),
        ).fetchone()
    if row is None:
        raise LookupError("message")
    return row


def _parse_reactions_json(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        emoji = str(item.get("emoji") or "").strip()
        if not emoji:
            continue
        try:
            count = max(0, int(item.get("count") or 0))
        except (TypeError, ValueError):
            count = 0
        if count <= 0:
            continue
        out.append({"emoji": emoji, "count": count, "me": bool(item.get("me"))})
    return out


def toggle_message_reaction(
    conn: sqlite3.Connection,
    dialog_id: int,
    msg_id: int,
    emoji: str | None,
    actor: str = "Владислав",
) -> dict:
    _ensure_v7_schema(conn)
    row = _find_dialog_message(conn, dialog_id, msg_id)
    reactions = _parse_reactions_json(row["reactions_json"])
    clean_emoji = str(emoji or "").strip()

    if not clean_emoji:
        next_reactions: list[dict] = []
        for item in reactions:
            if item["me"]:
                new_cnt = item["count"] - 1
                if new_cnt > 0:
                    next_reactions.append({"emoji": item["emoji"], "count": new_cnt, "me": False})
            else:
                next_reactions.append(item)
        reactions = next_reactions
    else:
        matched = False
        next_reactions = []
        for item in reactions:
            if item["emoji"] == clean_emoji:
                matched = True
                if item["me"]:
                    new_cnt = item["count"] - 1
                    if new_cnt > 0:
                        next_reactions.append({"emoji": clean_emoji, "count": new_cnt, "me": False})
                else:
                    next_reactions.append(
                        {"emoji": clean_emoji, "count": item["count"] + 1, "me": True}
                    )
            else:
                next_reactions.append(item)
        if not matched:
            next_reactions.append({"emoji": clean_emoji, "count": 1, "me": True})
        reactions = next_reactions

    now = utc_now()
    conn.execute(
        "UPDATE messages SET reactions_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(reactions, ensure_ascii=False), now, int(row["id"])),
    )
    conn.commit()
    return {
        "dialog_id": int(dialog_id),
        "message_id": int(row["id"]),
        "telegram_message_id": row["telegram_message_id"],
        "emoji": clean_emoji or None,
        "actor": str(actor or "Владислав").strip() or "Владислав",
        "reactions": reactions,
    }


def soft_delete_message(
    conn: sqlite3.Connection,
    dialog_id: int,
    msg_id: int,
    deleted_by: str = "Влад",
) -> dict:
    _ensure_v7_schema(conn)
    row = _find_dialog_message(conn, dialog_id, msg_id)
    now = utc_now()
    clean_actor = str(deleted_by or "Влад").strip() or "Влад"
    conn.execute(
        "UPDATE messages SET deleted_at = ?, deleted_by = ?, updated_at = ? WHERE id = ?",
        (now, clean_actor, now, int(row["id"])),
    )
    dlg = conn.execute(
        "SELECT lead_id FROM dialogs WHERE id = ?",
        (int(dialog_id),),
    ).fetchone()
    if dlg is not None and dlg["lead_id"] is not None:
        record_lead_event(
            conn,
            int(dlg["lead_id"]),
            "message_deleted",
            f"Удалено сообщение ({clean_actor})",
            meta={
                "dialog_id": int(dialog_id),
                "message_id": int(row["id"]),
                "telegram_message_id": row["telegram_message_id"],
                "deleted_by": clean_actor,
            },
            created_at=now,
            commit=False,
        )
    conn.commit()
    return {
        "dialog_id": int(dialog_id),
        "message_id": int(row["id"]),
        "telegram_message_id": row["telegram_message_id"],
        "deleted_at": now,
        "deleted_by": clean_actor,
        "deleted": True,
    }


def set_message_pinned(
    conn: sqlite3.Connection,
    dialog_id: int,
    msg_id: int,
    pinned: bool = True,
    *,
    unpin: bool | None = None,
) -> dict:
    _ensure_v7_schema(conn)
    row = _find_dialog_message(conn, dialog_id, msg_id)
    effective_pinned = False if unpin is True else (True if unpin is False else bool(pinned))
    now = utc_now()
    conn.execute(
        "UPDATE messages SET is_pinned = ?, updated_at = ? WHERE id = ?",
        (1 if effective_pinned else 0, now, int(row["id"])),
    )
    conn.commit()
    return {
        "dialog_id": int(dialog_id),
        "message_id": int(row["id"]),
        "telegram_message_id": row["telegram_message_id"],
        "is_pinned": effective_pinned,
    }


def set_dialog_chat_state(
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    pinned: bool | int | None = None,
    muted: bool | int | None = None,
    archived: bool | int | None = None,
) -> dict:
    _ensure_v7_schema(conn)
    did = int(dialog_id)
    existing = conn.execute("SELECT * FROM dialogs WHERE id = ?", (did,)).fetchone()
    if existing is None:
        raise LookupError("dialog")

    updates: list[str] = []
    params: list[Any] = []
    if pinned is not None:
        updates.append("is_pinned_chat = ?")
        params.append(1 if bool(int(pinned) if not isinstance(pinned, bool) else pinned) else 0)
    if muted is not None:
        updates.append("muted = ?")
        params.append(1 if bool(int(muted) if not isinstance(muted, bool) else muted) else 0)
    if archived is not None:
        updates.append("archived = ?")
        params.append(1 if bool(int(archived) if not isinstance(archived, bool) else archived) else 0)

    now = utc_now()
    if updates:
        updates.append("updated_at = ?")
        params.append(now)
        params.append(did)
        conn.execute(f"UPDATE dialogs SET {', '.join(updates)} WHERE id = ?", params)
        conn.commit()

    row = conn.execute("SELECT * FROM dialogs WHERE id = ?", (did,)).fetchone()
    return {
        "dialog_id": did,
        "is_pinned_chat": int(row["is_pinned_chat"] or 0),
        "muted": int(row["muted"] or 0),
        "archived": int(row["archived"] or 0),
        "updated_at": row["updated_at"],
    }


def _public_note(row: sqlite3.Row) -> dict:
    data = as_dict(row)
    raw_mentions = data.get("mentions_json")
    try:
        mentions = json.loads(raw_mentions) if raw_mentions else []
    except Exception:
        mentions = []
    data["mentions"] = mentions if isinstance(mentions, list) else []
    return data


def list_internal_notes(conn: sqlite3.Connection, dialog_id: int) -> list[dict]:
    _ensure_v7_schema(conn)
    rows = conn.execute(
        """
        SELECT * FROM internal_notes
        WHERE dialog_id = ?
        ORDER BY created_at ASC, id ASC
        """,
        (int(dialog_id),),
    ).fetchall()
    return [_public_note(r) for r in rows]


def create_internal_note(
    conn: sqlite3.Connection,
    dialog_id: int,
    author_user: str,
    body: str,
    mentions: list[str] | None = None,
) -> dict:
    _ensure_v7_schema(conn)
    did = int(dialog_id)
    dlg = conn.execute(
        "SELECT id, lead_id, title, username FROM dialogs WHERE id = ?",
        (did,),
    ).fetchone()
    if dlg is None:
        raise LookupError("dialog")

    clean_body = str(body or "").strip()
    if not clean_body:
        raise ValueError("Заметка не может быть пустой")
    clean_author = str(author_user or "Влад").strip() or "Влад"

    seen_lower: set[str] = set()
    clean_mentions: list[str] = []
    raw_candidates = list(mentions or []) + _MENTION_RE.findall(clean_body)
    for item in raw_candidates:
        token = str(item or "").strip().lstrip("@")
        if not token:
            continue
        low = token.casefold()
        if low in seen_lower:
            continue
        seen_lower.add(low)
        clean_mentions.append(token)

    now = utc_now()
    lead_id = int(dlg["lead_id"]) if dlg["lead_id"] is not None else None
    cur = conn.execute(
        """
        INSERT INTO internal_notes (dialog_id, lead_id, author_user, body, mentions_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            did,
            lead_id,
            clean_author,
            clean_body,
            json.dumps(clean_mentions, ensure_ascii=False),
            now,
        ),
    )

    chat_label = (dlg["title"] or dlg["username"] or f"Диалог #{did}").strip()
    for target in clean_mentions:
        push_notification(
            conn,
            user_target=target,
            kind="mention",
            title=f"{clean_author} упомянул @{target} ({chat_label})",
            body=clean_body[:280],
            dialog_id=did,
            lead_id=lead_id,
            commit=False,
        )

    conn.commit()
    row = conn.execute(
        "SELECT * FROM internal_notes WHERE id = ?",
        (int(cur.lastrowid),),
    ).fetchone()
    return _public_note(row)


def list_media_snippets(conn: sqlite3.Connection) -> list[dict]:
    _ensure_v7_schema(conn)
    rows = conn.execute("SELECT * FROM media_snippets ORDER BY id ASC").fetchall()
    out: list[dict] = []
    for row in rows:
        item = as_dict(row)
        try:
            item["attachments"] = json.loads(item.get("attachments_json") or "[]")
        except Exception:
            item["attachments"] = []
        try:
            item["macro_actions"] = (
                json.loads(item["macro_actions_json"])
                if item.get("macro_actions_json")
                else None
            )
        except Exception:
            item["macro_actions"] = None
        out.append(item)
    return out


def execute_video_macro(
    conn: sqlite3.Connection,
    lead_id: int,
    *,
    snooze_hours: int = 24,
) -> dict:
    _ensure_v7_schema(conn)
    lid = int(lead_id)
    lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lid,)).fetchone()
    if lead is None:
        raise LookupError("lead")

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S")
    hours = max(0, int(snooze_hours if snooze_hours is not None else 24))
    snooze_until = (
        (now_dt + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
        if hours > 0
        else None
    )

    conn.execute(
        """
        UPDATE leads
        SET video_status = 'videos_sent',
            videos_sent_at = ?,
            snooze_until = ?,
            snooze_cancel_on_reply = 1,
            updated_at = ?
        WHERE id = ?
        """,
        (now_iso, snooze_until, now_iso, lid),
    )
    ev = record_lead_event(
        conn,
        lid,
        "videos_sent",
        "Отправлен пакет видео (макрос SoftUGC)",
        meta={
            "video_status": "videos_sent",
            "videos_sent_at": now_iso,
            "snooze_hours": hours,
            "snooze_until": snooze_until,
        },
        created_at=now_iso,
        commit=False,
    )
    conn.commit()
    return {
        "lead_id": lid,
        "video_status": "videos_sent",
        "videos_sent_at": now_iso,
        "snooze_until": snooze_until,
        "snooze_hours": hours,
        "event": ev,
    }


def upsert_dialog_presence(
    conn: sqlite3.Connection,
    dialog_id: int,
    user_name: str,
    action: str = "viewing",
) -> dict:
    _ensure_v7_schema(conn)
    did = int(dialog_id)
    clean_user = str(user_name or "Влад").strip() or "Влад"
    clean_action = str(action or "viewing").strip() or "viewing"
    now = utc_now()
    conn.execute(
        """
        INSERT INTO dialog_presence (dialog_id, user_name, action, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(dialog_id) DO UPDATE SET
            user_name = excluded.user_name,
            action = excluded.action,
            updated_at = excluded.updated_at
        """,
        (did, clean_user, clean_action, now),
    )
    conn.commit()
    return {
        "dialog_id": did,
        "user_name": clean_user,
        "action": clean_action,
        "updated_at": now,
    }


def list_dialog_presence(
    conn: sqlite3.Connection,
    dialog_id: int,
    ttl_seconds: int = 45,
) -> list[dict]:
    _ensure_v7_schema(conn)
    did = int(dialog_id)
    ttl = max(1, int(ttl_seconds or 45))
    now_dt = datetime.now(timezone.utc)
    rows = conn.execute(
        "SELECT * FROM dialog_presence WHERE dialog_id = ?",
        (did,),
    ).fetchall()
    active: list[dict] = []
    for row in rows:
        item = as_dict(row)
        updated_dt = _parse_iso_dt(item.get("updated_at"))
        if updated_dt is None:
            continue
        if (now_dt - updated_dt).total_seconds() <= ttl:
            active.append(item)
    return active


def push_notification(
    conn: sqlite3.Connection,
    user_target: str = "all",
    kind: str = "info",
    title: str = "",
    body: str | None = None,
    dialog_id: int | None = None,
    lead_id: int | None = None,
    *,
    tg_sent_at: str | None = None,
    commit: bool = True,
) -> dict:
    _ensure_v7_schema(conn)
    clean_target = str(user_target or "all").strip().lstrip("@") or "all"
    clean_kind = str(kind or "info").strip() or "info"
    clean_title = str(title or clean_kind).strip() or clean_kind
    clean_body = str(body).strip() if body is not None else None
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO notifications
            (user_target, kind, dialog_id, lead_id, title, body, read_at, tg_sent_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
        """,
        (
            clean_target,
            clean_kind,
            int(dialog_id) if dialog_id is not None else None,
            int(lead_id) if lead_id is not None else None,
            clean_title,
            clean_body,
            tg_sent_at,
            now,
        ),
    )
    if commit:
        conn.commit()
    row = conn.execute(
        "SELECT * FROM notifications WHERE id = ?",
        (int(cur.lastrowid),),
    ).fetchone()
    return as_dict(row)


def list_notifications(
    conn: sqlite3.Connection,
    user_target: str = "all",
    unread_only: bool = False,
) -> list[dict]:
    _ensure_v7_schema(conn)
    clauses: list[str] = []
    params: list[Any] = []
    clean_target = str(user_target or "all").strip().lstrip("@")
    if clean_target and clean_target.lower() != "all":
        clauses.append("(lower(user_target) = lower(?) OR lower(user_target) = 'all')")
        params.append(clean_target)
    if unread_only:
        clauses.append("read_at IS NULL")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM notifications {where_sql} ORDER BY created_at DESC, id DESC",
        params,
    ).fetchall()
    return [as_dict(r) for r in rows]


def mark_notification_read(
    conn: sqlite3.Connection,
    notif_id: int | None = None,
) -> dict:
    _ensure_v7_schema(conn)
    now = utc_now()
    if notif_id is None:
        cur = conn.execute(
            "UPDATE notifications SET read_at = ? WHERE read_at IS NULL",
            (now,),
        )
        conn.commit()
        return {"updated": int(cur.rowcount or 0), "notif_id": None, "read_at": now}

    nid = int(notif_id)
    existing = conn.execute("SELECT id FROM notifications WHERE id = ?", (nid,)).fetchone()
    if existing is None:
        raise LookupError("notification")
    cur = conn.execute(
        "UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE id = ?",
        (now, nid),
    )
    conn.commit()
    return {"updated": int(cur.rowcount or 0), "notif_id": nid, "read_at": now}


def _extract_links_from_text(text: str | None) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    for match in _URL_RE.findall(str(text)):
        found.append(match.rstrip(".,;:!?)"))
    for match in _TG_LINK_RE.findall(str(text)):
        val = match if match.lower().startswith("http") else f"https://{match}"
        found.append(val.rstrip(".,;:!?)"))
    return found


def enrich_lead_profile(conn: sqlite3.Connection, lead_id: int) -> dict:
    _ensure_v7_schema(conn)
    lid = int(lead_id)
    lead_row = conn.execute("SELECT * FROM leads WHERE id = ?", (lid,)).fetchone()
    if lead_row is None:
        raise LookupError("lead")
    lead = as_dict(lead_row)

    tg_uid = lead.get("telegram_user_id")
    clean_uname = clean_tg_username(lead.get("username"))

    dlg_rows = conn.execute(
        """
        SELECT id, account_id, peer_id, username, title
        FROM dialogs
        WHERE lead_id = ?
           OR id = ?
           OR (? IS NOT NULL AND peer_id = ?)
        ORDER BY id ASC
        """,
        (
            lid,
            lead.get("dialog_id"),
            tg_uid,
            tg_uid,
        ),
    ).fetchall()
    dialog_ids = [int(r["id"]) for r in dlg_rows]

    profile_row = None
    if tg_uid is not None:
        profile_row = conn.execute(
            """
            SELECT * FROM peer_profiles
            WHERE peer_id = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (int(tg_uid),),
        ).fetchone()
    if profile_row is None and clean_uname:
        profile_row = conn.execute(
            """
            SELECT * FROM peer_profiles
            WHERE username IS NOT NULL AND lower(ltrim(trim(username), '@')) = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (clean_uname.lower(),),
        ).fetchone()
    profile = as_dict(profile_row) if profile_row is not None else {}

    rec_clauses = ["cr.lead_id = ?"]
    rec_params: list[Any] = [lid]
    if tg_uid is not None:
        rec_clauses.append("cr.telegram_user_id = ?")
        rec_params.append(int(tg_uid))
    if clean_uname:
        rec_clauses.append("lower(ltrim(trim(COALESCE(cr.username, '')), '@')) = ?")
        rec_params.append(clean_uname.lower())
    rec_row = conn.execute(
        f"""
        SELECT cr.*, c.name AS campaign_name, c.segment AS campaign_segment
        FROM campaign_recipients cr
        LEFT JOIN campaigns c ON c.id = cr.campaign_id
        WHERE {' OR '.join(rec_clauses)}
        ORDER BY (cr.lead_id = ?) DESC, cr.updated_at DESC, cr.id DESC
        LIMIT 1
        """,
        [*rec_params, lid],
    ).fetchone()
    rec = as_dict(rec_row) if rec_row is not None else None

    raw_links: list[str] = []
    for candidate in (
        lead.get("url"),
        lead.get("manual_action_url"),
        lead.get("company_domain"),
        profile.get("bio"),
        profile.get("personal_channel"),
        rec.get("website") if rec else None,
        rec.get("note") if rec else None,
    ):
        if candidate and isinstance(candidate, str) and "." in candidate and " " not in candidate.strip():
            val = candidate.strip()
            if not val.lower().startswith(("http://", "https://")) and not val.startswith("@"):
                val = f"https://{val}"
            raw_links.append(val)
        raw_links.extend(_extract_links_from_text(candidate))

    if dialog_ids:
        placeholders = ", ".join("?" for _ in dialog_ids)
        msg_rows = conn.execute(
            f"""
            SELECT text, entities_json
            FROM messages
            WHERE dialog_id IN ({placeholders}) AND deleted_at IS NULL
            ORDER BY id DESC
            LIMIT 200
            """,
            dialog_ids,
        ).fetchall()
        for mr in msg_rows:
            raw_links.extend(_extract_links_from_text(mr["text"]))
            if mr["entities_json"]:
                try:
                    ents = json.loads(mr["entities_json"])
                    for ent in ents or []:
                        if isinstance(ent, dict) and ent.get("url"):
                            raw_links.append(str(ent["url"]).strip())
                except Exception:
                    pass

    seen_links: set[str] = set()
    all_links: list[str] = []
    for link in raw_links:
        clean_link = str(link or "").strip()
        if not clean_link or clean_link.lower() in seen_links:
            continue
        seen_links.add(clean_link.lower())
        all_links.append(clean_link)

    website = (lead.get("url") or (rec.get("website") if rec else None) or "").strip() or None
    instagram = None
    telegram_channel = (profile.get("personal_channel") or "").strip() or None
    for link in all_links:
        low = link.lower()
        if "instagram.com/" in low and not instagram:
            instagram = link
        elif ("t.me/" in low or "telegram.me/" in low) and not telegram_channel:
            telegram_channel = link
        elif not website and "t.me/" not in low and "telegram.me/" not in low and "instagram.com/" not in low:
            website = link

    bio = (profile.get("bio") or "").strip() or None
    company = (lead.get("company") or (rec.get("company") if rec else None) or "").strip() or None
    who_is_summary = (lead.get("who_is_summary") or "").strip() or None
    if not who_is_summary:
        parts = [p for p in (company, rec.get("category") if rec else None, bio) if p]
        if parts:
            who_is_summary = " · ".join(parts)[:280]

    now = utc_now()
    update_fields: list[str] = []
    update_params: list[Any] = []
    if not (lead.get("who_is_summary") or "").strip() and who_is_summary:
        update_fields.append("who_is_summary = ?")
        update_params.append(who_is_summary)
    if not (lead.get("url") or "").strip() and website:
        update_fields.append("url = ?")
        update_params.append(website)
    if not (lead.get("company") or "").strip() and company:
        update_fields.append("company = ?")
        update_params.append(company)
    if not (lead.get("description") or "").strip() and bio:
        update_fields.append("description = ?")
        update_params.append(bio)
    if update_fields:
        update_fields.append("updated_at = ?")
        update_params.append(now)
        update_params.append(lid)
        conn.execute(f"UPDATE leads SET {', '.join(update_fields)} WHERE id = ?", update_params)

    record_lead_event(
        conn,
        lid,
        "profile_enriched",
        "Профиль лида обогащён (TG Bio, ссылки и Step 1)",
        meta={
            "links_count": len(all_links),
            "has_bio": bool(bio),
            "campaign_id": rec.get("campaign_id") if rec else None,
        },
        created_at=now,
        commit=False,
    )
    conn.commit()

    return {
        "lead_id": lid,
        "bio": bio,
        "personal_channel": telegram_channel,
        "is_premium": bool(profile.get("is_premium")),
        "is_verified": bool(profile.get("is_verified")),
        "who_is_summary": who_is_summary,
        "company": company,
        "website": website,
        "instagram": instagram,
        "telegram_channel": telegram_channel,
        "links": all_links,
        "lead_source": lead.get("lead_source"),
        "step1_text": rec.get("step1_text") if rec else None,
        "hook": rec.get("hook") if rec else None,
        "campaign": (
            {
                "campaign_id": rec.get("campaign_id"),
                "campaign_name": rec.get("campaign_name"),
                "step1_text": rec.get("step1_text"),
                "hook": rec.get("hook"),
                "their_angle": rec.get("their_angle"),
                "our_angle": rec.get("our_angle"),
                "current_step": rec.get("current_step"),
                "status": rec.get("status"),
            }
            if rec is not None
            else None
        ),
    }


def dialog_matches_vlad_queue(
    row: dict,
    queue_key: str,
    *,
    now: datetime | None = None,
) -> bool:
    key = str(queue_key or "all").strip().lower()
    is_archived = int(row.get("archived") or 0) == 1
    if key == "archived":
        return is_archived
    if is_archived:
        return False
    if key in ("", "all"):
        return True
    if key in ("unread", "waiting_videos", "videos_sent", "videos_silent_24h", "whales"):
        from app.digest import is_closed_lead_status

        if is_closed_lead_status(row.get("lead_status"), row.get("lead_airtable_status")):
            return False
    if key == "unread":
        return int(row.get("unread_count") or 0) > 0

    video_status = str(row.get("video_status") or "none").strip().lower()
    if key == "waiting_videos":
        return video_status in ("waiting_videos", "waiting", "requested")
    if key == "videos_sent":
        return video_status == "videos_sent"
    if key == "videos_silent_24h":
        if video_status != "videos_sent":
            return False
        if int(row.get("last_from_peer") or 0) != 0:
            return False
        now_dt = _parse_iso_dt(now) if now is not None else datetime.now(timezone.utc)
        snooze_dt = _parse_iso_dt(row.get("snooze_until"))
        if snooze_dt is not None and snooze_dt > now_dt:
            return False
        ref_dt = _parse_iso_dt(row.get("videos_sent_at") or row.get("last_message_at"))
        if ref_dt is None:
            return False
        return (now_dt - ref_dt) >= timedelta(hours=24)
    if key == "whales":
        deal_val = 0.0
        for field in ("amount", "lead_amount", "monthly_value", "pool_usd"):
            try:
                deal_val = max(deal_val, float(row.get(field) or 0))
            except (TypeError, ValueError):
                continue
        return deal_val >= 5000.0
    return False


def compute_vlad_queue_counts(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> dict:
    _ensure_v7_schema(conn)
    now_dt = _parse_iso_dt(now) if now is not None else datetime.now(timezone.utc)
    rows = conn.execute(
        """
        SELECT
            d.*,
            l.status AS lead_status,
            l.airtable_status AS lead_airtable_status,
            l.amount AS amount,
            l.monthly_value AS monthly_value,
            l.pool_usd AS pool_usd,
            l.video_status AS video_status,
            l.videos_sent_at AS videos_sent_at,
            l.snooze_until AS snooze_until
        FROM dialogs d
        LEFT JOIN leads l ON l.id = COALESCE(
            d.lead_id,
            (
                SELECT l2.id FROM leads l2
                WHERE l2.telegram_user_id = d.peer_id
                  AND (l2.account_id = d.account_id OR l2.account_id IS NULL)
                ORDER BY l2.account_id DESC, l2.id ASC
                LIMIT 1
            ),
            (
                SELECT l3.id FROM leads l3
                WHERE l3.telegram_user_id = d.peer_id
                ORDER BY l3.id ASC
                LIMIT 1
            )
        )
        WHERE d.peer_type = 'user'
          AND COALESCE(d.is_group, 0) = 0
          AND COALESCE(d.peer_id, 0) != 178220800
          AND lower(COALESCE(d.username, '')) != 'spambot'
        """
    ).fetchall()

    keys = (
        "all",
        "unread",
        "waiting_videos",
        "videos_sent",
        "videos_silent_24h",
        "whales",
        "archived",
    )
    counts = {k: 0 for k in keys}
    for row in rows:
        item = as_dict(row)
        for k in keys:
            if dialog_matches_vlad_queue(item, k, now=now_dt):
                counts[k] += 1
    return counts


def cancel_snooze_on_incoming_reply(conn: sqlite3.Connection, dialog_id: int) -> dict:
    _ensure_v7_schema(conn)
    did = int(dialog_id)
    dlg = conn.execute(
        "SELECT id, lead_id, peer_id FROM dialogs WHERE id = ?",
        (did,),
    ).fetchone()
    if dlg is None:
        raise LookupError("dialog")

    clauses = ["dialog_id = ?"]
    params: list[Any] = [did]
    if dlg["lead_id"] is not None:
        clauses.append("id = ?")
        params.append(int(dlg["lead_id"]))
    if dlg["peer_id"] is not None:
        clauses.append("telegram_user_id = ?")
        params.append(int(dlg["peer_id"]))

    lead_rows = conn.execute(
        f"""
        SELECT id, status, airtable_status, snooze_until, COALESCE(snooze_cancel_on_reply, 1) AS cancel_on_reply
        FROM leads
        WHERE ({' OR '.join(clauses)})
          AND snooze_until IS NOT NULL
        """,
        params,
    ).fetchall()

    from app.digest import is_closed_lead_status

    now = utc_now()
    cancelled_ids: list[int] = []
    for lr in lead_rows:
        if int(lr["cancel_on_reply"] or 0) != 1:
            continue
        if is_closed_lead_status(lr["status"], lr["airtable_status"]):
            continue
        lid = int(lr["id"])
        prev_snooze = lr["snooze_until"]
        conn.execute(
            "UPDATE leads SET snooze_until = NULL, updated_at = ? WHERE id = ?",
            (now, lid),
        )
        record_lead_event(
            conn,
            lid,
            "snooze_cancelled",
            "Авто-отмена Snooze после входящего сообщения от клиента",
            meta={"dialog_id": did, "previous_snooze_until": prev_snooze},
            created_at=now,
            commit=False,
        )
        cancelled_ids.append(lid)

    if cancelled_ids:
        conn.commit()
    return {
        "dialog_id": did,
        "cancelled_count": len(cancelled_ids),
        "lead_ids": cancelled_ids,
    }
