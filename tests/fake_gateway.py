"""In-memory FakeGateway test double extracted from app.telegram_gateway."""
import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import inspect
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any

from app.db import utc_now
from app.telegram_gateway import (
    GatewayError,
    SESSION_HEALTH,
    TelegramGateway,
    _format_schedule_date_label,
    _history_limit,
    _inbox_limit,
    _normalize_phone_e164,
    _parse_schedule_date,
    _private_incoming,
    _private_outgoing,
    _validate_phone_send_inputs,
    classify_tg_user_safety,
    listening_event,
    parse_spambot_details,
    render_formatted_html,
)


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
        filename: str | None = None,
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
            "filename": filename,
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
                "filename": filename,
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
