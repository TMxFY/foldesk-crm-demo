"""Lightweight HTTP adapter for self-hosted WAHA (GOWS engine) sidecar."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import os
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

from app.db import (
    get_wa_number_cache,
    upsert_wa_number_cache,
    utc_now,
)
from app.telegram_gateway import GatewayError

_US_COUNTRY_PREFIX_LEN = 11
_WA_DEFAULT_BASE_URL = "http://127.0.0.1:3088"
_WA_ALLOWED_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")
_WA_LOCAL_HOUR_START = 9
_WA_LOCAL_HOUR_END = 18

_STEP1_LINK_RE = re.compile(
    r"(?i)(?:https?://|www\.|bit\.ly/|tinyurl\.com/|t\.me/|wa\.me/|softugc\.com\b"
    r"|\b[a-z0-9][a-z0-9-]{1,62}\.(?:com|io|ai|co|net|org|app|dev|ru|uk|me|ly|gg|xyz)\b(?:/|\b))"
)

# Longest-prefix-first UTC offsets for business-hour gating (standard approximations).
_E164_UTC_OFFSETS: tuple[tuple[str, int], ...] = (
    ("353", 0),
    ("351", 0),
    ("357", 2),
    ("380", 2),
    ("359", 2),
    ("372", 2),
    ("371", 2),
    ("370", 2),
    ("420", 1),
    ("972", 2),
    ("966", 3),
    ("971", 4),
    ("995", 4),
    ("374", 4),
    ("994", 4),
    ("44", 0),
    ("34", 1),
    ("33", 1),
    ("49", 1),
    ("39", 1),
    ("31", 1),
    ("32", 1),
    ("48", 1),
    ("41", 1),
    ("43", 1),
    ("46", 1),
    ("45", 1),
    ("47", 1),
    ("30", 2),
    ("40", 2),
    ("90", 3),
    ("7", 3),
    ("1", -5),
)


class WhatsAppProtocol463Error(GatewayError):
    """Raised when WhatsApp / WAHA signals rate limit, 463 restriction, or spam block."""


def _normalize_wa_e164_digits(phone: str | int | None) -> str:
    raw = str(phone or "").strip()
    if "@" in raw:
        raw = raw.split("@", 1)[0]
    if ":" in raw:
        raw = raw.split(":", 1)[0]
    return re.sub(r"\D", "", raw)


def _format_wa_e164(phone: str | int | None) -> str:
    digits = _normalize_wa_e164_digits(phone)
    return f"+{digits}" if digits else ""


def _validate_wa_proxy_url(proxy_url: str | None) -> str | None:
    clean = str(proxy_url or "").strip()
    if not clean:
        return None
    parsed = urlparse(clean)
    if parsed.scheme.lower() not in _WA_ALLOWED_PROXY_SCHEMES:
        raise GatewayError(
            "Прокси WhatsApp должен начинаться с http://, https:// или socks5://"
        )
    if not parsed.hostname or parsed.port is None:
        raise GatewayError(
            "Укажите прокси WhatsApp с хостом и портом вида socks5://user:pass@host:port"
        )
    return clean


def _parse_iso_dt_utc(raw_ts: str | None) -> datetime | None:
    text = str(raw_ts or "").strip()
    if not text:
        return None
    norm = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        try:
            dt = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _wa_monotonic_mid(raw_wa_id: str, ts_sec: float | int | None = None) -> int:
    digest = hashlib.sha256(str(raw_wa_id or "").encode("utf-8")).digest()
    suffix = int.from_bytes(digest[:4], "big") % 10000
    if ts_sec is None:
        ts_val = int(datetime.now(timezone.utc).timestamp())
    else:
        try:
            ts_val = int(float(ts_sec))
        except (TypeError, ValueError):
            ts_val = int(datetime.now(timezone.utc).timestamp())
    ts_val = max(1, ts_val)
    return (ts_val % 200_000_000) * 10000 + suffix


def is_us_cold_wa_blocked(phone: str | int | None, *, has_inbound_csw: bool = False) -> bool:
    """Block cold WhatsApp outreach to US +1 numbers unless an inbound CSW window is active."""
    if has_inbound_csw:
        return False
    digits = _normalize_wa_e164_digits(phone)
    return len(digits) == _US_COUNTRY_PREFIX_LEN and digits.startswith("1")


def is_wa_error_463(exc_or_text: Exception | str | None) -> bool:
    """Detect WhatsApp 463/429/rate-limit/spam/block signals."""
    if isinstance(exc_or_text, WhatsAppProtocol463Error):
        return True
    blob = str(exc_or_text or "").lower()
    if not blob:
        return False
    return any(
        tok in blob
        for tok in (
            "463",
            "429",
            "rate-overlimit",
            "rate overlimit",
            "too many requests",
            "blocked",
            "spam",
        )
    )


def has_forbidden_step1_link(text: str | None) -> bool:
    """Disallow URLs and bare domains in cold Step 1 WhatsApp messages."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return _STEP1_LINK_RE.search(raw) is not None


def wa_warmup_daily_cap(
    created_at: str | None,
    *,
    now_dt: datetime | None = None,
    configured_limit: int = 25,
) -> tuple[int, int]:
    """Return (day_num, allowed_daily_cap) with fail-closed Day 1-3 = 0 protection."""
    now_utc = (
        now_dt.astimezone(timezone.utc)
        if now_dt is not None and now_dt.tzinfo is not None
        else (now_dt.replace(tzinfo=timezone.utc) if now_dt is not None else datetime.now(timezone.utc))
    )
    created_utc = _parse_iso_dt_utc(created_at)
    if created_utc is None:
        return 1, 0
    day_num = max(1, (now_utc - created_utc).days + 1)
    try:
        cfg_cap = max(0, int(configured_limit))
    except (TypeError, ValueError):
        cfg_cap = 25
    if day_num <= 3:
        return day_num, 0
    if day_num <= 7:
        return day_num, min(8, cfg_cap)
    if day_num <= 10:
        return day_num, min(18, cfg_cap)
    if day_num <= 14:
        return day_num, min(25, cfg_cap)
    return day_num, min(30, cfg_cap)


def _utc_offset_for_phone(phone: str | int | None) -> int:
    digits = _normalize_wa_e164_digits(phone)
    for prefix, offset in _E164_UTC_OFFSETS:
        if digits.startswith(prefix):
            return offset
    return 0


def is_within_wa_local_window(
    phone: str | int | None,
    *,
    now_dt: datetime | None = None,
) -> tuple[bool, int]:
    """Allow cold WA sends strictly during 09:00-17:59 recipient local time."""
    now_utc = (
        now_dt.astimezone(timezone.utc)
        if now_dt is not None and now_dt.tzinfo is not None
        else (now_dt.replace(tzinfo=timezone.utc) if now_dt is not None else datetime.now(timezone.utc))
    )
    offset = _utc_offset_for_phone(phone)
    local_hour = (now_utc + timedelta(hours=offset)).hour
    allowed = _WA_LOCAL_HOUR_START <= local_hour < _WA_LOCAL_HOUR_END
    return allowed, local_hour


def mark_wa_account_cooldown(
    conn,
    account_id: int,
    reason: str,
    *,
    hours: int = 24,
) -> None:
    """Persist account cooldown (kv_settings + last_error) after 463/429/protocol block."""
    if conn is None:
        return
    clipped = str(reason or "WhatsApp cooldown").strip()[:480]
    until_dt = datetime.now(timezone.utc) + timedelta(hours=max(1, int(hours)))
    until_iso = until_dt.isoformat()
    try:
        from app.outreach import set_account_cooldown_until

        set_account_cooldown_until(conn, int(account_id), until_iso)
    except Exception:
        conn.execute(
            "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES (?, ?, ?)",
            (f"account_cooldown_until:{int(account_id)}", until_iso, utc_now()),
        )
    conn.execute(
        "UPDATE accounts SET last_error = ?, updated_at = ? WHERE id = ?",
        (clipped, utc_now(), int(account_id)),
    )
    conn.commit()


def check_wa_reply_ratio_breaker(
    conn,
    account_id: int,
    *,
    min_sends: int = 15,
    min_ratio: float = 0.10,
    window_days: int = 7,
    now_dt: datetime | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Pause cold WA outreach when >=min_sends unique dialogs have <min_ratio reply rate."""
    if conn is None:
        return False, {"cold_sent": 0, "replied": 0, "reply_ratio": 1.0, "window_days": window_days}
    ref_now = (
        now_dt.astimezone(timezone.utc)
        if now_dt is not None and now_dt.tzinfo is not None
        else (now_dt.replace(tzinfo=timezone.utc) if now_dt is not None else datetime.now(timezone.utc))
    )
    cutoff = (ref_now - timedelta(days=max(1, int(window_days)))).isoformat()
    row = conn.execute(
        """
        SELECT
            COUNT(DISTINCT d.id) AS cold_sent,
            COUNT(DISTINCT CASE WHEN EXISTS (
                SELECT 1 FROM messages mi
                WHERE mi.dialog_id = d.id AND mi.direction = 'in'
            ) THEN d.id END) AS replied
        FROM dialogs d
        JOIN messages mo ON mo.dialog_id = d.id
        WHERE d.account_id = ?
          AND mo.direction = 'out'
          AND mo.sent_at >= ?
        """,
        (int(account_id), cutoff),
    ).fetchone()
    cold_sent = int(row[0] or 0) if row else 0
    replied = int(row[1] or 0) if row else 0
    ratio = (replied / cold_sent) if cold_sent > 0 else 1.0
    tripped = cold_sent >= int(min_sends) and ratio < float(min_ratio)
    return tripped, {
        "cold_sent": cold_sent,
        "replied": replied,
        "reply_ratio": round(ratio, 4),
        "window_days": int(window_days),
    }


def evaluate_wa_cold_send_guard(
    conn,
    account_row: dict[str, Any] | None,
    recipient_phone: str | int | None,
    text: str | None,
    *,
    now_dt: datetime | None = None,
    has_inbound_csw: bool = False,
) -> tuple[bool, str]:
    """Run all Step 1 WhatsApp anti-ban guards in deterministic order."""
    if is_us_cold_wa_blocked(recipient_phone, has_inbound_csw=has_inbound_csw):
        return False, "us_cold_wa_blocked"
    if has_forbidden_step1_link(text):
        return False, "step1_link_forbidden"
    acc = account_row if isinstance(account_row, dict) else {}
    cfg_limit = int(acc.get("daily_limit") or 25)
    day_num, cap = wa_warmup_daily_cap(
        acc.get("created_at"),
        now_dt=now_dt,
        configured_limit=cfg_limit,
    )
    if cap <= 0:
        return False, f"warmup_day_{day_num}_blocked"
    now_utc = (
        now_dt.astimezone(timezone.utc)
        if now_dt is not None and now_dt.tzinfo is not None
        else (now_dt.replace(tzinfo=timezone.utc) if now_dt is not None else datetime.now(timezone.utc))
    )
    today_iso = now_utc.strftime("%Y-%m-%d")
    sent_date = str(acc.get("sent_date") or "")[:10]
    sent_today = int(acc.get("sent_today") or 0) if sent_date == today_iso else 0
    if sent_today >= cap:
        return False, f"warmup_daily_cap_reached:{sent_today}/{cap}"
    in_window, local_hour = is_within_wa_local_window(recipient_phone, now_dt=now_utc)
    if not in_window:
        return False, f"outside_local_window:{local_hour:02d}h"
    acc_id = acc.get("id")
    if conn is not None and acc_id is not None:
        tripped, stats = check_wa_reply_ratio_breaker(conn, int(acc_id), now_dt=now_utc)
        if tripped:
            return False, f"reply_ratio_breaker:{stats['replied']}/{stats['cold_sent']}"
    return True, "ok"


def parse_waha_webhook_event(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert WAHA webhook payload into apply_incoming-compatible dict."""
    if not isinstance(payload, dict):
        return None
    event = str(payload.get("event") or "").strip().lower()
    if event not in ("message", "message.any"):
        return None
    msg = payload.get("payload")
    if not isinstance(msg, dict):
        return None
    if msg.get("fromMe") is True:
        return None
    raw_from = str(msg.get("from") or msg.get("chatId") or "").strip()
    if not raw_from or "@g.us" in raw_from or "status@broadcast" in raw_from:
        return None
    body = str(msg.get("body") or msg.get("text") or "").strip()
    if not body:
        return None
    digits = _normalize_wa_e164_digits(raw_from)
    if not digits:
        return None
    raw_ts = msg.get("timestamp")
    ts_sec: float | None = None
    if raw_ts is not None:
        try:
            ts_val = float(raw_ts)
            if ts_val > 10_000_000_000:
                ts_val /= 1000.0
            ts_sec = ts_val
        except (TypeError, ValueError):
            ts_sec = None
    if ts_sec is not None:
        sent_at = datetime.fromtimestamp(ts_sec, tz=timezone.utc).isoformat()
    else:
        sent_at = utc_now()
    raw_id = str(msg.get("id") or f"{digits}:{sent_at}:{body[:24]}")
    data_obj = msg.get("_data") if isinstance(msg.get("_data"), dict) else {}
    push_name = str(
        msg.get("notifyName")
        or msg.get("pushName")
        or data_obj.get("notifyName")
        or data_obj.get("PushName")
        or f"+{digits}"
    ).strip()
    session = str(payload.get("session") or "default").strip() or "default"
    return {
        "peer_id": int(digits),
        "phone": f"+{digits}",
        "name": push_name,
        "text": body,
        "telegram_message_id": _wa_monotonic_mid(raw_id, ts_sec),
        "sent_at": sent_at,
        "provider": "whatsapp",
        "session": session,
    }


def session_name_for(session_path: str | None) -> str:
    """Derive safe WAHA session name from CRM session_path."""
    raw = str(session_path or "default").strip()
    stem = Path(raw).stem if raw else "default"
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_-")
    if not cleaned:
        cleaned = "default"
    if not cleaned.lower().startswith("wa_"):
        cleaned = f"wa_{cleaned}"
    return cleaned[:48]


def _proxy_dict_from_url(proxy_url: str | None) -> dict[str, str] | None:
    validated = _validate_wa_proxy_url(proxy_url)
    if not validated:
        return None
    parsed = urlparse(validated)
    server = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    out: dict[str, str] = {"server": server}
    if parsed.username:
        out["username"] = parsed.username
    if parsed.password:
        out["password"] = parsed.password
    return out


class WahaWhatsAppGateway:
    """Async httpx adapter around a self-hosted WAHA (GOWS) container."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[Any]] | None = None,
        require_proxy: bool | None = None,
        webhook_url: str | None = None,
        webhook_secret: str | None = None,
        timeout_sec: float = 20.0,
    ) -> None:
        raw_base = base_url if base_url is not None else os.getenv("WAHA_BASE_URL", _WA_DEFAULT_BASE_URL)
        self.base_url = str(raw_base or _WA_DEFAULT_BASE_URL).strip().rstrip("/")
        self.api_key = str(
            api_key if api_key is not None else os.getenv("WAHA_API_KEY", "")
        ).strip()
        self.webhook_url = str(
            webhook_url if webhook_url is not None else os.getenv("WAHA_WEBHOOK_URL", "")
        ).strip()
        self.webhook_secret = str(
            webhook_secret if webhook_secret is not None else os.getenv("WAHA_WEBHOOK_SECRET", "")
        ).strip()
        if require_proxy is None:
            env_req = os.getenv("WAHA_REQUIRE_PROXY", "").strip().lower()
            self.require_proxy = env_req in ("1", "true", "yes", "on")
        else:
            self.require_proxy = bool(require_proxy)
        self._timeout_sec = float(timeout_sec)
        self._external_client = client is not None
        self._client: httpx.AsyncClient | None = client
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._proxies: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._seen_poll_ids: dict[str, set[int]] = {}
        self._listeners: dict[str, asyncio.Event] = {}

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout_sec)
        return self._client

    def _headers(self, *, accept: str = "application/json") -> dict[str, str]:
        headers = {"Accept": accept}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        return headers

    def _session_lock(self, session_path: str) -> asyncio.Lock:
        key = session_name_for(session_path)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def listening_event(self, session_path: str) -> asyncio.Event:
        key = session_name_for(session_path)
        ev = self._listeners.get(key)
        if ev is None:
            ev = asyncio.Event()
            self._listeners[key] = ev
        return ev

    def set_proxy(self, session_path: str, proxy_url: str | None) -> None:
        key = session_name_for(session_path)
        cleaned = _validate_wa_proxy_url(proxy_url)
        if cleaned:
            self._proxies[key] = cleaned
        else:
            self._proxies.pop(key, None)

    def clear_session(self, session_path: str) -> None:
        key = session_name_for(session_path)
        self._proxies.pop(key, None)
        self._seen_poll_ids.pop(key, None)

    def _proxy_config_for(self, session_path: str) -> dict[str, str] | None:
        key = session_name_for(session_path)
        return _proxy_dict_from_url(self._proxies.get(key))

    async def apply_proxy(self, session_path: str, proxy_url: str | None) -> None:
        self.set_proxy(session_path, proxy_url)
        name = session_name_for(session_path)
        payload = self._build_session_config(session_path)
        try:
            await self._request("PUT", f"/api/sessions/{name}", json={"config": payload})
        except GatewayError:
            # Session may not exist yet in WAHA; proxy stays stored for start_login.
            return

    def _build_session_config(self, session_path: str) -> dict[str, Any]:
        cfg: dict[str, Any] = {}
        proxy_cfg = self._proxy_config_for(session_path)
        if proxy_cfg is not None:
            cfg["proxy"] = proxy_cfg
        if self.webhook_url:
            hook: dict[str, Any] = {
                "url": self.webhook_url,
                "events": ["message"],
            }
            if self.webhook_secret:
                hook["customHeaders"] = [
                    {"name": "X-Waha-Webhook-Secret", "value": self.webhook_secret}
                ]
            cfg["webhooks"] = [hook]
        return cfg

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        accept: str = "application/json",
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        client = self._get_client()
        try:
            resp = await client.request(
                method,
                url,
                params=params,
                json=json,
                headers=self._headers(accept=accept),
            )
        except httpx.HTTPError as exc:
            raise GatewayError(f"Нет связи с WAHA ({self.base_url}): {exc}") from exc
        if resp.status_code in (429, 463):
            raise WhatsAppProtocol463Error(
                f"WAHA rate limit HTTP {resp.status_code}: {resp.text[:240]}"
            )
        if resp.status_code >= 400:
            detail = resp.text[:300]
            if is_wa_error_463(detail):
                raise WhatsAppProtocol463Error(f"WAHA HTTP {resp.status_code}: {detail}")
            raise GatewayError(f"WAHA HTTP {resp.status_code} ({path}): {detail}")
        return resp

    async def _ensure_session_started(self, session_path: str) -> dict[str, Any]:
        name = session_name_for(session_path)
        cfg = self._build_session_config(session_path)
        body: dict[str, Any] = {"name": name, "start": True}
        if cfg:
            body["config"] = cfg
        try:
            resp = await self._request("POST", "/api/sessions", json=body)
            return resp.json() if resp.content else {"name": name}
        except GatewayError as exc:
            low = str(exc).lower()
            if "422" in low or "409" in low or "already exist" in low:
                resp = await self._request("POST", f"/api/sessions/{name}/start")
                return resp.json() if resp.content else {"name": name}
            raise

    async def _get_session_info(self, session_path: str) -> dict[str, Any]:
        name = session_name_for(session_path)
        resp = await self._request("GET", f"/api/sessions/{name}")
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {}

    def _extract_me_fields(self, info: dict[str, Any]) -> dict[str, Any]:
        me = info.get("me") if isinstance(info.get("me"), dict) else {}
        me_id = str(me.get("id") or "").strip()
        digits = _normalize_wa_e164_digits(me_id)
        push_name = str(me.get("pushName") or me.get("name") or "").strip() or None
        return {
            "wa_jid": me_id or None,
            "phone": f"+{digits}" if digits else None,
            "telegram_user_id": int(digits) if digits.isdigit() else None,
            "name": push_name,
            "telegram_name": push_name,
        }

    async def request_code(
        self,
        phone: str,
        session_path: str,
        *,
        auth_mode: str = "qr",
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        if proxy_url is not None:
            self.set_proxy(session_path, proxy_url)
        name = session_name_for(session_path)
        await self._ensure_session_started(session_path)
        info = await self._get_session_info(session_path)
        if str(info.get("status") or "").upper() == "WORKING":
            me_fields = self._extract_me_fields(info)
            jid = me_fields.get("wa_jid") or name
            return {
                "phone_code_hash": f"wa:connected:{jid}",
                "qr_code": None,
                "pairing_code": None,
                **me_fields,
            }
        norm_mode = "code" if str(auth_mode or "qr").strip().lower() == "code" else "qr"
        if norm_mode == "code":
            digits = _normalize_wa_e164_digits(phone)
            if len(digits) < 8:
                raise GatewayError("Укажите номер телефона в международном формате (+...)")
            resp = await self._request(
                "POST",
                f"/api/{name}/auth/request-code",
                json={"phoneNumber": digits},
            )
            data = resp.json() if resp.content else {}
            code = str(data.get("code") or "").strip()
            if not code:
                raise GatewayError("WAHA не вернул код сопряжения")
            return {
                "phone_code_hash": f"wa:code:{name}",
                "pairing_code": code,
                "qr_code": None,
            }

        last_err: Exception | None = None
        for attempt in range(6):
            try:
                resp = await self._request(
                    "GET",
                    f"/api/{name}/auth/qr",
                    params={"format": "image"},
                    accept="image/png",
                )
                content = resp.content or b""
                if content.startswith(b"\x89PNG") and len(content) > 100:
                    encoded = base64.b64encode(content).decode("ascii")
                    return {
                        "phone_code_hash": f"wa:qr:{name}",
                        "qr_code": f"data:image/png;base64,{encoded}",
                        "pairing_code": None,
                    }
                last_err = GatewayError("WAHA вернул пустой или невалидный PNG QR")
            except GatewayError as exc:
                last_err = exc
            if attempt < 5:
                await self._sleep_fn(0.5)
        raise GatewayError(f"Не удалось получить реальный QR из WAHA: {last_err}")

    async def confirm_code(
        self,
        phone: str,
        code: str,
        phone_code_hash: str,
        session_path: str,
    ) -> dict[str, Any]:
        del phone, code, phone_code_hash
        info = await self._get_session_info(session_path)
        status = str(info.get("status") or "").upper()
        me_fields = self._extract_me_fields(info)
        if status != "WORKING" or not me_fields.get("wa_jid"):
            raise GatewayError(
                f"Сессия WhatsApp ещё не авторизована (status={status or 'UNKNOWN'}). "
                "Отсканируйте реальный QR-код на телефоне и повторите проверку."
            )
        return {
            "status": "connected",
            **me_fields,
        }

    async def confirm_password(self, password: str, session_path: str) -> dict[str, Any]:
        del password, session_path
        raise GatewayError("Для WhatsApp пароль 2FA не поддерживается — используйте QR-код")

    async def session_health(self, session_path: str) -> dict[str, Any]:
        try:
            info = await self._get_session_info(session_path)
        except GatewayError as exc:
            return {"health": "offline", "last_error": str(exc)[:300]}
        status = str(info.get("status") or "").upper()
        if status == "WORKING":
            return {"health": "active", "last_error": None}
        if status in ("SCAN_QR_CODE", "STARTING"):
            return {"health": "unauthorized", "last_error": f"WAHA status={status}"}
        return {"health": "offline", "last_error": f"WAHA status={status or 'UNKNOWN'}"}

    async def check_exists(
        self,
        session_path: str,
        phone_e164: str,
        *,
        conn=None,
    ) -> dict[str, Any]:
        """Single-shot WhatsApp number existence check backed by eternal SQLite whatsapp_number_cache."""
        norm_e164 = _format_wa_e164(phone_e164)
        digits = _normalize_wa_e164_digits(norm_e164)
        if not norm_e164 or not digits:
            raise GatewayError("Некорректный номер телефона для проверки WhatsApp")
        if conn is not None:
            cached = get_wa_number_cache(conn, norm_e164)
            if cached is not None:
                return {
                    **cached,
                    "cached": True,
                }
        name = session_name_for(session_path)
        resp = await self._request(
            "GET",
            "/api/contacts/check-exists",
            params={"phone": digits, "session": name},
        )
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            data = {}
        exists = bool(data.get("numberExists") or data.get("exists"))
        wa_jid = str(data.get("chatId") or data.get("jid") or "").strip() or None
        if conn is not None:
            row = upsert_wa_number_cache(
                conn,
                norm_e164,
                exists,
                wa_jid=wa_jid,
                source_session=name,
            )
            return {**row, "cached": False}
        return {
            "phone_e164": norm_e164,
            "exists_on_wa": exists,
            "wa_jid": wa_jid,
            "checked_at": utc_now(),
            "source_session": name,
            "cached": False,
        }

    async def check_numbers(
        self,
        session_path: str,
        phones: list[str],
        *,
        conn=None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for raw_phone in phones:
            norm = _format_wa_e164(raw_phone)
            if not norm:
                continue
            results.append(await self.check_exists(session_path, norm, conn=conn))
        return results

    async def send_message(
        self,
        session_path: str,
        peer_target: str | int,
        text: str,
        *,
        is_cold_step1: bool = False,
        account_row: dict[str, Any] | None = None,
        conn=None,
        has_inbound_csw: bool = False,
    ) -> dict[str, Any]:
        name = session_name_for(session_path)
        digits = _normalize_wa_e164_digits(peer_target)
        if not digits:
            raise GatewayError("Некорректный номер получателя WhatsApp")
        msg_text = str(text or "").strip()
        if not msg_text:
            raise GatewayError("Пустое сообщение WhatsApp")
        if not self._proxies.get(name) and isinstance(account_row, dict):
            row_proxy = str(account_row.get("proxy_url") or "").strip()
            if row_proxy:
                try:
                    self.set_proxy(session_path, row_proxy)
                except (GatewayError, ValueError):
                    pass
        if self.require_proxy and not self._proxies.get(name):
            raise GatewayError(
                "Отправка WhatsApp заблокирована: не задан выделенный прокси на сессию"
            )
        if is_cold_step1:
            if is_us_cold_wa_blocked(digits, has_inbound_csw=has_inbound_csw):
                raise GatewayError("Холодная отправка WhatsApp на US +1 номера запрещена")
            if has_forbidden_step1_link(msg_text):
                raise GatewayError("Ссылки и домены запрещены в первом сообщении WhatsApp (Step 1)")
            if conn is not None and isinstance(account_row, dict):
                allowed, reason = evaluate_wa_cold_send_guard(
                    conn,
                    account_row,
                    digits,
                    msg_text,
                    has_inbound_csw=has_inbound_csw,
                )
                if not allowed:
                    raise GatewayError(f"WhatsApp Step 1 отклонён анти-бан защитой: {reason}")
        chat_id = f"{digits}@c.us"
        try:
            await self._request(
                "POST",
                "/api/startTyping",
                json={"session": name, "chatId": chat_id},
            )
            await self._sleep_fn(random.uniform(3.0, 7.0))
            await self._request(
                "POST",
                "/api/stopTyping",
                json={"session": name, "chatId": chat_id},
            )
            resp = await self._request(
                "POST",
                "/api/sendText",
                json={"session": name, "chatId": chat_id, "text": msg_text},
            )
        except Exception as exc:
            if is_wa_error_463(exc):
                if conn is not None and isinstance(account_row, dict) and account_row.get("id") is not None:
                    mark_wa_account_cooldown(conn, int(account_row["id"]), str(exc))
                if not isinstance(exc, WhatsAppProtocol463Error):
                    raise WhatsAppProtocol463Error(str(exc)) from exc
            raise
        data = resp.json() if resp.content else {}
        raw_id = str(data.get("id") or f"{digits}:{utc_now()}")
        return {
            "telegram_message_id": _wa_monotonic_mid(raw_id),
            "sent_at": utc_now(),
            "wa_message_id": raw_id,
        }

    async def load_inbox(self, session_path: str, limit: int = 30) -> list[dict[str, Any]]:
        name = session_name_for(session_path)
        resp = await self._request(
            "GET",
            f"/api/{name}/chats",
            params={"limit": max(1, int(limit))},
        )
        raw_chats = resp.json() if resp.content else []
        if not isinstance(raw_chats, list):
            return []
        out: list[dict[str, Any]] = []
        for chat in raw_chats:
            if not isinstance(chat, dict):
                continue
            chat_id = str(chat.get("id") or "").strip()
            if not chat_id or "@g.us" in chat_id or "status@broadcast" in chat_id:
                continue
            digits = _normalize_wa_e164_digits(chat_id)
            if not digits:
                continue
            last_msg = chat.get("lastMessage") if isinstance(chat.get("lastMessage"), dict) else {}
            ts_raw = last_msg.get("timestamp") or chat.get("timestamp")
            try:
                ts_val = float(ts_raw) if ts_raw is not None else None
                if ts_val is not None and ts_val > 10_000_000_000:
                    ts_val /= 1000.0
            except (TypeError, ValueError):
                ts_val = None
            sent_at = (
                datetime.fromtimestamp(ts_val, tz=timezone.utc).isoformat()
                if ts_val is not None
                else utc_now()
            )
            out.append(
                {
                    "peer_id": int(digits),
                    "phone": f"+{digits}",
                    "name": str(chat.get("name") or f"+{digits}").strip(),
                    "last_message": str(last_msg.get("body") or "").strip(),
                    "last_message_at": sent_at,
                    "provider": "whatsapp",
                }
            )
        return out

    async def fetch_messages(
        self,
        session_path: str,
        peer_target: str | int,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Fetch incoming and outgoing WhatsApp messages for a peer chat from WAHA."""
        name = session_name_for(session_path)
        digits = _normalize_wa_e164_digits(peer_target)
        if not digits:
            return []
        eff_limit = max(1, min(int(limit or 50), 100))
        resp = await self._request(
            "GET",
            f"/api/{name}/chats/{digits}@c.us/messages",
            params={"limit": eff_limit},
        )
        items = resp.json() if resp.content else []
        if not isinstance(items, list):
            return []
        messages: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            body = str(item.get("body") or item.get("text") or "").strip()
            if not body:
                continue
            raw_ts = item.get("timestamp")
            ts_sec: float | None = None
            if raw_ts is not None:
                try:
                    ts_val = float(raw_ts)
                    if ts_val > 10_000_000_000:
                        ts_val /= 1000.0
                    ts_sec = ts_val
                except (TypeError, ValueError):
                    ts_sec = None
            sent_at = (
                datetime.fromtimestamp(ts_sec, tz=timezone.utc).isoformat()
                if ts_sec is not None
                else utc_now()
            )
            raw_id = str(item.get("id") or f"{digits}:{sent_at}:{body[:24]}")
            direction = "out" if item.get("fromMe") is True else "in"
            messages.append(
                {
                    "telegram_message_id": _wa_monotonic_mid(raw_id, ts_sec),
                    "direction": direction,
                    "text": body,
                    "sent_at": sent_at,
                }
            )
        messages.sort(
            key=lambda m: (str(m.get("sent_at") or ""), int(m["telegram_message_id"]))
        )
        return messages

    async def delete_session(self, session_path: str) -> None:
        """Delete a WAHA session remotely (ignoring 404/network errors) and clear local state."""
        name = session_name_for(session_path)
        try:
            await self._request("DELETE", f"/api/sessions/{name}")
        except GatewayError:
            pass
        finally:
            self.clear_session(session_path)

    async def watch_private(
        self,
        session_path: str,
        on_message: Callable[[dict[str, Any]], Any],
        *,
        poll_interval: float = 15.0,
        **kwargs,
    ) -> None:
        """Fallback poller for incoming WhatsApp messages when webhook isn't reachable."""
        del kwargs
        name = session_name_for(session_path)
        ready = self.listening_event(session_path)
        seen = self._seen_poll_ids.setdefault(name, set())
        ready.set()
        while True:
            try:
                chats = await self.load_inbox(session_path, limit=25)
                for chat in chats:
                    digits = _normalize_wa_e164_digits(chat.get("phone"))
                    if not digits:
                        continue
                    resp = await self._request(
                        "GET",
                        f"/api/{name}/chats/{digits}@c.us/messages",
                        params={"limit": 5},
                    )
                    items = resp.json() if resp.content else []
                    if not isinstance(items, list):
                        continue
                    for item in items:
                        if not isinstance(item, dict) or item.get("fromMe") is True:
                            continue
                        parsed = parse_waha_webhook_event(
                            {"event": "message", "session": name, "payload": item}
                        )
                        if parsed is None:
                            continue
                        mid = int(parsed["telegram_message_id"])
                        if mid in seen:
                            continue
                        seen.add(mid)
                        res = on_message(parsed)
                        if inspect.isawaitable(res):
                            await res
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await self._sleep_fn(max(1.0, float(poll_interval)))

    async def _close(self, session_path: str) -> None:
        del session_path

    async def close_all(self) -> None:
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None


WhatsAppGateway = WahaWhatsAppGateway
