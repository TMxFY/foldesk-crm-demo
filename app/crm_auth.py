from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable
import urllib.parse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.db import as_dict, locked_conn, utc_now
from app.runtime_config import is_ephemeral_runtime
from app.static_assets import compute_static_asset_version
from app.security import (
    MAX_TRACKED_IPS,
    _PUBLIC_EXACT_PATHS,
    extract_client_ip,
    has_valid_mcp_api_key,
    is_auth_enforced,
)

_PUBLIC_EXACT_PATHS.add("/api/auth/webapp")

AUTH_COOKIE_NAME = "foldesk_auth"
SESSION_TTL_DAYS = 30
SESSION_MAX_AGE = 86400 * SESSION_TTL_DAYS
LOGIN_WINDOW_SECONDS = 600.0
LOGIN_MAX_FAILURES = 8
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,64}$")
_TOKEN_SIGN_SECRET = b"foldesk_crm_persistent_auth_v1_secret"
_PROCESS_FALLBACK_SECRET = secrets.token_bytes(32)
_REVOKED_TOKENS: set[str] = set()
_VERIFIED_SAFE_HASHES: set[tuple[int, str]] = set()
_TOKEN_USER_CACHE_LOCK = threading.Lock()
_TOKEN_USER_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_TOKEN_USER_CACHE_TTL = 15.0
_TOKEN_USER_CACHE_MAX = 256


def _resolve_auth_db_key(conn: sqlite3.Connection | None) -> str | None:
    if conn is None:
        return None
    cached = getattr(conn, "_db_file_path", None)
    if cached:
        raw = str(cached).strip()
        if not raw or raw == ":memory:":
            return None
        try:
            resolved = str(Path(raw).resolve())
        except OSError:
            resolved = raw
        if resolved != raw:
            try:
                setattr(conn, "_db_file_path", resolved)
            except Exception:
                pass
        return resolved
    try:
        with locked_conn(conn):
            rows = conn.execute("PRAGMA database_list").fetchall()
        for r in rows:
            name = r[1] if not isinstance(r, dict) else r.get("name")
            file_p = r[2] if not isinstance(r, dict) else r.get("file")
            if name == "main":
                fp = str(file_p or "").strip()
                if fp and fp != ":memory:":
                    try:
                        resolved = str(Path(fp).resolve())
                    except OSError:
                        resolved = fp
                    try:
                        setattr(conn, "_db_file_path", resolved)
                    except Exception:
                        pass
                    return resolved
                return None
    except sqlite3.Error:
        return None
    return None


def invalidate_auth_token_cache(
    token: str | None = None,
    user_id: int | None = None,
    db_key: str | None = None,
) -> None:
    with _TOKEN_USER_CACHE_LOCK:
        if token is None and user_id is None and db_key is None:
            _TOKEN_USER_CACHE.clear()
            return
        to_delete = []
        for k, (_, cached_user) in _TOKEN_USER_CACHE.items():
            if db_key is not None and k[0] != db_key:
                continue
            if token is not None and k[1] != token:
                continue
            if user_id is not None and int(cached_user.get("id") or -1) != int(user_id):
                continue
            to_delete.append(k)
        for k in to_delete:
            _TOKEN_USER_CACHE.pop(k, None)


def _cache_auth_token_user(
    conn: sqlite3.Connection | None,
    token: str,
    user_pub: dict[str, Any] | None,
) -> None:
    if not token or user_pub is None:
        return
    db_key = _resolve_auth_db_key(conn)
    if not db_key:
        return
    key = (db_key, token)
    exp_m = time.monotonic() + _TOKEN_USER_CACHE_TTL
    with _TOKEN_USER_CACHE_LOCK:
        _TOKEN_USER_CACHE.pop(key, None)
        while len(_TOKEN_USER_CACHE) >= _TOKEN_USER_CACHE_MAX:
            _TOKEN_USER_CACHE.pop(next(iter(_TOKEN_USER_CACHE)), None)
        _TOKEN_USER_CACHE[key] = (exp_m, dict(user_pub))


def resolve_cached_request_user(
    conn: sqlite3.Connection | None, request: Request
) -> dict[str, Any] | None:
    db_key = _resolve_auth_db_key(conn)
    if not db_key:
        return None
    tokens = _extract_candidate_tokens(request)
    if not tokens:
        return None
    token = tokens[0]
    if not token or token in _REVOKED_TOKENS:
        return None
    if token.startswith("u") and "." in token and _parse_stateless_token(token) is None:
        return None
    now_m = time.monotonic()
    key = (db_key, token)
    with _TOKEN_USER_CACHE_LOCK:
        hit = _TOKEN_USER_CACHE.get(key)
        if hit is not None:
            exp_m, cached_user = hit
            if now_m < exp_m:
                _TOKEN_USER_CACHE[key] = _TOKEN_USER_CACHE.pop(key)
                return dict(cached_user)
            _TOKEN_USER_CACHE.pop(key, None)
    return None
_ENV_PASSWORD_KEYS: dict[str, str] = {
    "tim": "CRM_ADMIN_PASSWORD",
    "vlad": "CRM_VLAD_PASSWORD",
    "operator": "CRM_OPERATOR_PASSWORD",
}
DEFAULT_CRM_USERS: tuple[tuple[str, str, str, str], ...] = (
    ("tim", "TimFoldesk2026!", "Тимофей (Owner)", "admin"),
    ("vlad", "VladSales2026!", "Влад (Sales)", "sales"),
    ("operator", "Operator2026!", "Оператор (Outreach)", "operator"),
)
_LEAKED_DEFAULT_PASSWORDS = frozenset(pwd for _, pwd, _, _ in DEFAULT_CRM_USERS)


def _get_signing_secret(conn: sqlite3.Connection | None = None) -> bytes:
    env_secret = os.getenv("CRM_AUTH_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    if is_ephemeral_runtime() and not is_auth_enforced():
        return _TOKEN_SIGN_SECRET
    if conn is not None:
        try:
            with locked_conn(conn):
                row = conn.execute(
                    "SELECT value FROM kv_settings WHERE key = 'crm_auth_secret_v2'"
                ).fetchone()
                if row and str(row[0] or "").strip():
                    return str(row[0]).strip().encode("utf-8")
                generated = secrets.token_hex(32)
                conn.execute(
                    """
                    INSERT INTO kv_settings (key, value, updated_at)
                    VALUES ('crm_auth_secret_v2', ?, ?)
                    ON CONFLICT(key) DO NOTHING
                    """,
                    (generated, utc_now()),
                )
                conn.commit()
                row2 = conn.execute(
                    "SELECT value FROM kv_settings WHERE key = 'crm_auth_secret_v2'"
                ).fetchone()
                if row2 and str(row2[0] or "").strip():
                    return str(row2[0]).strip().encode("utf-8")
                return generated.encode("utf-8")
        except sqlite3.Error:
            pass
    return _PROCESS_FALLBACK_SECRET


def _sign_stateless_token(
    user_id: int,
    exp_unix: int,
    nonce: str,
    conn: sqlite3.Connection | None = None,
    pwd_hash: str = "",
) -> str:
    secret = _get_signing_secret(conn)
    pwd_tag = hashlib.sha256(str(pwd_hash or "").encode("utf-8")).hexdigest()[:12]
    msg = f"u{int(user_id)}.{int(exp_unix)}.{nonce}.{pwd_tag}".encode("utf-8")
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return f"u{int(user_id)}.{int(exp_unix)}.{nonce}.{sig}"


def _parse_stateless_token(token: str) -> tuple[int, int, str, str] | None:
    if not token or not token.startswith("u") or "." not in token:
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    uid_part, exp_part, nonce, sig = parts
    if not nonce or len(sig) != 64:
        return None
    try:
        uid = int(uid_part[1:])
        exp_unix = int(exp_part)
    except ValueError:
        return None
    if int(time.time()) >= exp_unix:
        return None
    return uid, exp_unix, nonce, sig


def _verify_stateless_token_uid(
    token: str,
    conn: sqlite3.Connection | None = None,
    pwd_hash: str = "",
) -> tuple[int, int] | None:
    parsed = _parse_stateless_token(token)
    if parsed is None:
        return None
    uid, exp_unix, nonce, _ = parsed
    expected = _sign_stateless_token(
        uid, exp_unix, nonce, conn=conn, pwd_hash=pwd_hash
    )
    if hmac.compare_digest(token, expected):
        return uid, exp_unix
    return None


def _ensure_revoked_tokens_table(conn: sqlite3.Connection) -> None:
    with locked_conn(conn):
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crm_revoked_tokens (
                token_sha256 TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )
            """
        )


def _token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_token_revoked(conn: sqlite3.Connection, token: str) -> bool:
    if token in _REVOKED_TOKENS:
        return True
    try:
        with locked_conn(conn):
            row = conn.execute(
                "SELECT 1 FROM crm_revoked_tokens WHERE token_sha256 = ? AND expires_at >= ? LIMIT 1",
                (_token_sha256(token), int(time.time())),
            ).fetchone()
            return row is not None
    except sqlite3.Error:
        return False


def hash_password(password: str, salt: str | None = None) -> str:
    clean_salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        clean_salt.encode("utf-8"),
        120_000,
    )
    return f"pbkdf2_sha256${clean_salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt, _ = parts
    candidate = hash_password(password, salt=salt)
    return hmac.compare_digest(candidate, stored_hash)


def _public_user(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = as_dict(row) if not isinstance(row, dict) else dict(row)
    return {
        "id": int(d["id"]),
        "username": str(d["username"]),
        "display_name": str(d["display_name"]),
        "role": str(d.get("role") or "operator"),
        "created_at": str(d.get("created_at") or ""),
    }


def ensure_default_crm_users(conn: sqlite3.Connection) -> None:
    with locked_conn(conn):
        _ensure_revoked_tokens_table(conn)
        conn.execute(
            "DELETE FROM crm_revoked_tokens WHERE expires_at < ?",
            (int(time.time()),),
        )
        now = utc_now()
        enforced = is_auth_enforced()
        for idx, (username, default_password, display_name, role) in enumerate(
            DEFAULT_CRM_USERS, start=1
        ):
            env_key = _ENV_PASSWORD_KEYS.get(username, "")
            env_pwd = os.getenv(env_key, "").strip() if env_key else ""
            row = conn.execute(
                "SELECT id, password_hash FROM crm_users WHERE lower(username) = lower(?)",
                (username,),
            ).fetchone()
            if row is not None:
                uid = int(row["id"])
                stored_hash = str(row["password_hash"] or "")
                if env_pwd:
                    if not verify_password(env_pwd, stored_hash):
                        new_hash = hash_password(env_pwd)
                        conn.execute(
                            "UPDATE crm_users SET password_hash = ?, updated_at = ? WHERE id = ?",
                            (new_hash, now, uid),
                        )
                        conn.execute(
                            "DELETE FROM crm_auth_sessions WHERE user_id = ?",
                            (uid,),
                        )
                        invalidate_auth_token_cache(user_id=uid, db_key=_resolve_auth_db_key(conn))
                        _VERIFIED_SAFE_HASHES.add((uid, new_hash))
                elif enforced and (uid, stored_hash) not in _VERIFIED_SAFE_HASHES:
                    if any(
                        verify_password(leaked, stored_hash)
                        for leaked in _LEAKED_DEFAULT_PASSWORDS
                    ):
                        new_hash = hash_password(secrets.token_urlsafe(24))
                        conn.execute(
                            "UPDATE crm_users SET password_hash = ?, updated_at = ? WHERE id = ?",
                            (new_hash, now, uid),
                        )
                        conn.execute(
                            "DELETE FROM crm_auth_sessions WHERE user_id = ?",
                            (uid,),
                        )
                        invalidate_auth_token_cache(user_id=uid, db_key=_resolve_auth_db_key(conn))
                        _VERIFIED_SAFE_HASHES.add((uid, new_hash))
                    else:
                        _VERIFIED_SAFE_HASHES.add((uid, stored_hash))
                continue

            if env_pwd:
                pwd_hash = hash_password(env_pwd)
            elif enforced:
                pwd_hash = hash_password(secrets.token_urlsafe(24))
            else:
                # Deterministic salt for local/test defaults keeps DB initialization fast and reproducible
                seed_salt = hashlib.sha256(
                    f"foldesk_seed_{username}_{idx}".encode("utf-8")
                ).hexdigest()[:32]
                pwd_hash = hash_password(default_password, salt=seed_salt)
            cur = conn.execute(
                """
                INSERT INTO crm_users (username, password_hash, display_name, role, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (username, pwd_hash, display_name, role, now, now),
            )
            if enforced and not env_pwd and cur.lastrowid:
                _VERIFIED_SAFE_HASHES.add((int(cur.lastrowid), pwd_hash))
        conn.commit()


def list_crm_users(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    with locked_conn(conn):
        rows = conn.execute(
            "SELECT id, username, display_name, role, created_at FROM crm_users ORDER BY id ASC"
        ).fetchall()
    return [_public_user(r) for r in rows if r is not None]


def _create_session(
    conn: sqlite3.Connection, user_id: int, pwd_hash: str = ""
) -> str:
    with locked_conn(conn):
        if not pwd_hash:
            prow = conn.execute(
                "SELECT password_hash FROM crm_users WHERE id = ?", (int(user_id),)
            ).fetchone()
            pwd_hash = str(prow["password_hash"] or "") if prow else ""
        now_dt = datetime.now(timezone.utc)
        exp_dt = now_dt + timedelta(days=SESSION_TTL_DAYS)
        exp_unix = int(exp_dt.timestamp())
        nonce = secrets.token_urlsafe(24)
        token = _sign_stateless_token(
            int(user_id), exp_unix, nonce, conn=conn, pwd_hash=pwd_hash
        )
        _REVOKED_TOKENS.discard(token)
        invalidate_auth_token_cache(token=token, db_key=_resolve_auth_db_key(conn))
        now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S")
        exp_iso = exp_dt.strftime("%Y-%m-%dT%H:%M:%S")
        conn.execute(
            """
            INSERT OR REPLACE INTO crm_auth_sessions (token, user_id, created_at, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (token, int(user_id), now_iso, exp_iso),
        )
        conn.commit()
        return token


def _extract_candidate_tokens(request: Request) -> list[str]:
    candidates: list[str] = []
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        bearer = auth_header[7:].strip()
        if bearer:
            candidates.append(bearer)
    header_tok = (request.headers.get("x-foldesk-token") or "").strip()
    if header_tok and header_tok not in candidates:
        candidates.append(header_tok)
    cookie_tok = (request.cookies.get(AUTH_COOKIE_NAME) or "").strip()
    if cookie_tok and cookie_tok not in candidates:
        candidates.append(cookie_tok)
    return candidates


def extract_request_token(request: Request) -> str | None:
    candidates = _extract_candidate_tokens(request)
    return candidates[0] if candidates else None


def resolve_request_crm_user(
    conn: sqlite3.Connection, request: Request
) -> dict[str, Any] | None:
    with locked_conn(conn):
        for token in _extract_candidate_tokens(request):
            user = get_user_by_token(conn, token)
            if user is not None:
                return user
        return None


def get_user_by_token(conn: sqlite3.Connection, token: str | None) -> dict[str, Any] | None:
    with locked_conn(conn):
        if not token or _is_token_revoked(conn, token):
            return None
        now_iso = utc_now()
        row = conn.execute(
            """
            SELECT u.id, u.username, u.display_name, u.role, u.created_at, s.expires_at
            FROM crm_auth_sessions s
            JOIN crm_users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if row is not None:
            if str(row["expires_at"] or "") < now_iso:
                conn.execute("DELETE FROM crm_auth_sessions WHERE token = ?", (token,))
                conn.commit()
                invalidate_auth_token_cache(token=token, db_key=_resolve_auth_db_key(conn))
                return None
            user_pub = _public_user(row)
            _cache_auth_token_user(conn, token, user_pub)
            return user_pub

        # Stateless HMAC token recovery across container restarts / R2 restores
        parsed = _parse_stateless_token(token)
        if parsed is not None:
            candidate_uid, exp_unix, _, _ = parsed
            urow = conn.execute(
                "SELECT id, username, display_name, role, password_hash, created_at FROM crm_users WHERE id = ? ORDER BY id ASC LIMIT 1",
                (int(candidate_uid),),
            ).fetchone()
            if urow is None:
                ensure_default_crm_users(conn)
                urow = conn.execute(
                    "SELECT id, username, display_name, role, password_hash, created_at FROM crm_users WHERE id = ? ORDER BY id ASC LIMIT 1",
                    (int(candidate_uid),),
                ).fetchone()
            if urow is not None:
                verified = _verify_stateless_token_uid(
                    token, conn=conn, pwd_hash=str(urow["password_hash"] or "")
                )
                if verified is not None and verified[0] == int(urow["id"]):
                    exp_iso = datetime.fromtimestamp(
                        exp_unix, tz=timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%S")
                    try:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO crm_auth_sessions (token, user_id, created_at, expires_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (token, int(urow["id"]), now_iso, exp_iso),
                        )
                        conn.commit()
                    except Exception:
                        pass
                    user_pub = _public_user(urow)
                    _cache_auth_token_user(conn, token, user_pub)
                    return user_pub
        return None


def verify_telegram_webapp_init_data(
    init_data: str,
    bot_token: str,
) -> dict[str, Any] | None:
    clean_init = str(init_data or "").strip()
    clean_token = str(bot_token or "").strip()
    if not clean_init or not clean_token:
        return None
    try:
        pairs = urllib.parse.parse_qsl(clean_init, keep_blank_values=True)
    except Exception:
        return None
    if not pairs:
        return None
    params = dict(pairs)
    received_hash = str(params.get("hash") or "").strip().lower()
    if not received_hash:
        return None
    data_check_string = "\n".join(
        f"{k}={v}" for k, v in sorted((k, v) for k, v in pairs if k != "hash")
    )
    secret_key = hmac.new(
        b"WebAppData", clean_token.encode("utf-8"), hashlib.sha256
    ).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        return None
    raw_user = params.get("user")
    if not raw_user:
        return None
    try:
        parsed_user = json.loads(raw_user)
    except Exception:
        return None
    if not isinstance(parsed_user, dict) or not parsed_user.get("id"):
        return None
    return parsed_user


def _team_telegram_whitelist(
    conn: sqlite3.Connection,
    bot_chat_id: str = "",
) -> set[int]:
    allowed: set[int] = {978069541, 700100}
    raw_admin_ids = os.getenv("TELEGRAM_ADMIN_IDS", "")
    for part in re.split(r"[,;\s]+", raw_admin_ids):
        part = part.strip()
        if part.lstrip("-").isdigit():
            allowed.add(int(part))
    for chat_cand in (
        bot_chat_id,
        os.getenv("BOT_CHAT_ID", ""),
        os.getenv("TELEGRAM_CHAT_ID", ""),
    ):
        clean_c = str(chat_cand or "").strip()
        if clean_c.lstrip("-").isdigit():
            allowed.add(int(clean_c))
    try:
        with locked_conn(conn):
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(accounts)").fetchall()
            }
            if "telegram_user_id" in cols:
                for r in conn.execute(
                    "SELECT telegram_user_id FROM accounts WHERE telegram_user_id IS NOT NULL"
                ).fetchall():
                    if r[0] is not None and str(r[0]).lstrip("-").isdigit():
                        allowed.add(int(r[0]))
    except sqlite3.Error:
        pass
    return allowed


def authenticate_telegram_miniapp(
    conn: sqlite3.Connection,
    init_data: str = "",
    tg_user_id: int | None = None,
) -> tuple[dict[str, Any], str]:
    with locked_conn(conn):
        ensure_default_crm_users(conn)
        clean_init = str(init_data or "").strip()
        resolved_tg_id: int | None = None
        if clean_init:
            from app.digest import resolve_colleague_bot_credentials

            bot_token, bot_chat_id = resolve_colleague_bot_credentials(conn)
            tg_user = verify_telegram_webapp_init_data(clean_init, bot_token)
            if tg_user is None:
                raise PermissionError("Недействительная подпись Telegram Mini App")
            resolved_tg_id = int(tg_user["id"])
            allowed_ids = _team_telegram_whitelist(conn, bot_chat_id=bot_chat_id)
            if resolved_tg_id not in allowed_ids:
                raise PermissionError("Доступ в CRM разрешён только участникам команды")
        elif not is_auth_enforced() and tg_user_id is not None:
            resolved_tg_id = int(tg_user_id)
        else:
            raise PermissionError("Требуется подписанный initData Telegram Mini App")

        target_username = "vlad" if int(resolved_tg_id) == 978069541 else "tim"
        row = conn.execute(
            "SELECT * FROM crm_users WHERE lower(username) = lower(?)",
            (target_username,),
        ).fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM crm_users ORDER BY id ASC LIMIT 1").fetchone()
        if row is None:
            raise PermissionError("Пользователь CRM не найден")
        user_pub = _public_user(row)
        assert user_pub is not None
        token = _create_session(conn, user_pub["id"], pwd_hash=str(row["password_hash"]))
        return user_pub, token


def authenticate_crm_user(
    conn: sqlite3.Connection,
    username: str = "",
    password: str = "",
) -> tuple[dict[str, Any], str]:
    clean_u = str(username or "").strip()
    clean_p = str(password or "")
    if not clean_p:
        raise ValueError("Неверный логин или пароль")
    with locked_conn(conn):
        if is_auth_enforced():
            ensure_default_crm_users(conn)
            if clean_p in _LEAKED_DEFAULT_PASSWORDS:
                raise PermissionError("Неверный логин или пароль")
        if not clean_u:
            cnt_row = conn.execute("SELECT COUNT(*) FROM crm_users").fetchone()
            if not cnt_row or int(cnt_row[0] or 0) == 0:
                ensure_default_crm_users(conn)
            quick_pin = os.getenv("CRM_QUICK_PIN", "").strip()
            if quick_pin and hmac.compare_digest(
                clean_p.encode("utf-8"), quick_pin.encode("utf-8")
            ):
                trow = conn.execute(
                    "SELECT * FROM crm_users WHERE lower(username) = 'tim' ORDER BY id ASC LIMIT 1"
                ).fetchone()
                if trow is not None:
                    user_pub = _public_user(trow)
                    assert user_pub is not None
                    token = _create_session(
                        conn, user_pub["id"], pwd_hash=str(trow["password_hash"])
                    )
                    return user_pub, token
            for urow in conn.execute("SELECT * FROM crm_users ORDER BY id ASC").fetchall():
                if verify_password(clean_p, str(urow["password_hash"] or "")):
                    user_pub = _public_user(urow)
                    assert user_pub is not None
                    token = _create_session(
                        conn, user_pub["id"], pwd_hash=str(urow["password_hash"])
                    )
                    return user_pub, token
            raise PermissionError("Неверный логин или пароль")
        row = conn.execute(
            "SELECT * FROM crm_users WHERE lower(username) = lower(?)",
            (clean_u,),
        ).fetchone()
        if row is None or not verify_password(clean_p, str(row["password_hash"])):
            raise PermissionError("Неверный логин или пароль")
        user_pub = _public_user(row)
        assert user_pub is not None
        token = _create_session(conn, user_pub["id"], pwd_hash=str(row["password_hash"]))
        return user_pub, token


def register_crm_user(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    display_name: str = "",
    role: str = "operator",
) -> tuple[dict[str, Any], str]:
    clean_u = str(username or "").strip()
    clean_p = str(password or "")
    if len(clean_u) < 3 or not USERNAME_RE.match(clean_u):
        raise ValueError("Логин должен содержать минимум 3 символа (латиница, цифры, _, ., -)")
    if len(clean_p) < 4:
        raise ValueError("Пароль должен быть не короче 4 символов")
    with locked_conn(conn):
        existing = conn.execute(
            "SELECT id FROM crm_users WHERE lower(username) = lower(?)",
            (clean_u,),
        ).fetchone()
        if existing is not None:
            raise FileExistsError("Пользователь с таким логином уже существует")

        clean_display = str(display_name or "").strip() or clean_u
        clean_role = str(role or "operator").strip().lower()
        if clean_role not in ("admin", "sales", "operator"):
            clean_role = "operator"

        now = utc_now()
        pwd_hash = hash_password(clean_p)
        cur = conn.execute(
            """
            INSERT INTO crm_users (username, password_hash, display_name, role, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (clean_u, pwd_hash, clean_display, clean_role, now, now),
        )
        user_id = int(cur.lastrowid)
        conn.commit()
        row = conn.execute("SELECT * FROM crm_users WHERE id = ?", (user_id,)).fetchone()
        user_pub = _public_user(row)
        assert user_pub is not None
        token = _create_session(conn, user_id, pwd_hash=pwd_hash)
        return user_pub, token


def logout_crm_token(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        _REVOKED_TOKENS.add(token)
        invalidate_auth_token_cache(token=token)
        exp_unix = int(time.time()) + SESSION_MAX_AGE
        parts = token.split(".")
        if len(parts) == 4:
            try:
                exp_unix = max(int(parts[1]), int(time.time()) + 60)
            except ValueError:
                pass
        with locked_conn(conn):
            try:
                _ensure_revoked_tokens_table(conn)
                conn.execute(
                    "DELETE FROM crm_revoked_tokens WHERE expires_at < ?",
                    (int(time.time()),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO crm_revoked_tokens (token_sha256, expires_at) VALUES (?, ?)",
                    (_token_sha256(token), exp_unix),
                )
            except sqlite3.Error:
                pass
            conn.execute("DELETE FROM crm_auth_sessions WHERE token = ?", (token,))
            conn.commit()


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    forwarded_proto = (
        (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    )
    return forwarded_proto == "https"


def _set_auth_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        path="/",
        samesite="lax",
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=_is_https_request(request),
    )


def _get_login_failure_bucket(
    request: Request,
) -> tuple[dict[str, list[float]], str, list[float], float]:
    failures: dict[str, list[float]] | None = getattr(
        request.app.state, "_login_failures", None
    )
    if failures is None:
        failures = {}
        request.app.state._login_failures = failures
    now = time.time()
    cutoff = now - LOGIN_WINDOW_SECONDS
    if len(failures) > MAX_TRACKED_IPS:
        stale = [
            ip
            for ip, ts_list in failures.items()
            if not ts_list or all(ts < cutoff for ts in ts_list)
        ]
        for ip in stale:
            failures.pop(ip, None)
        while len(failures) > MAX_TRACKED_IPS:
            failures.pop(next(iter(failures)), None)
    client_ip = extract_client_ip(request)
    recent = [ts for ts in failures.get(client_ip, ()) if ts >= cutoff]
    failures[client_ip] = recent
    return failures, client_ip, recent, now


class AuthLoginIn(BaseModel):
    username: str = ""
    password: str


class AuthWebAppIn(BaseModel):
    init_data: str = ""
    tg_user_id: int | None = None
    telegram_user_id: int | None = None


class AuthRegisterIn(BaseModel):
    username: str
    password: str
    display_name: str = ""
    role: str = "operator"


def register_auth_routes(
    app: FastAPI,
    templates: Any,
    asset_version_fn: Callable[[], str] | None = None,
) -> None:
    resolve_asset_v = asset_version_fn or compute_static_asset_version

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        login_tpl = templates.env.loader.searchpath[0] if templates.env.loader else ""
        from pathlib import Path

        asset_v = resolve_asset_v()
        if login_tpl and (Path(login_tpl) / "login.html").exists():
            return templates.TemplateResponse(
                request,
                "login.html",
                {"request": request, "asset_v": asset_v},
            )
        return templates.TemplateResponse(
            request,
            "index.html",
            {"request": request, "default_view_mode": "sheet", "asset_v": asset_v},
        )

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        conn = request.app.state.conn
        with locked_conn(conn):
            user = resolve_request_crm_user(conn, request)
            if is_auth_enforced() and user is None:
                return {
                    "ok": True,
                    "authenticated": False,
                    "user": None,
                    "users": [],
                }
            return {
                "ok": True,
                "authenticated": user is not None,
                "user": user,
                "users": list_crm_users(conn),
            }

    @app.get("/api/auth/users")
    def auth_users_list(request: Request):
        conn = request.app.state.conn
        with locked_conn(conn):
            if is_auth_enforced():
                user = resolve_request_crm_user(conn, request)
                if user is None and not has_valid_mcp_api_key(request):
                    raise HTTPException(status_code=401, detail="Требуется авторизация в CRM")
            return {"ok": True, "users": list_crm_users(conn)}

    @app.post("/api/auth/webapp")
    def auth_webapp(body: AuthWebAppIn, request: Request, response: Response):
        conn = request.app.state.conn
        try:
            with locked_conn(conn):
                user, token = authenticate_telegram_miniapp(
                    conn,
                    init_data=body.init_data,
                    tg_user_id=body.tg_user_id or body.telegram_user_id,
                )
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        _set_auth_cookie(response, request, token)
        return {
            "ok": True,
            "authenticated": True,
            "token": token,
            "user": user,
        }

    @app.post("/api/auth/login")
    def auth_login(body: AuthLoginIn, request: Request, response: Response):
        conn = request.app.state.conn
        failures, client_ip, recent, now = _get_login_failure_bucket(request)
        if len(recent) >= LOGIN_MAX_FAILURES:
            raise HTTPException(
                status_code=429,
                detail="Слишком много неудачных попыток входа. Подождите 10 минут.",
            )
        try:
            with locked_conn(conn):
                user, token = authenticate_crm_user(conn, body.username, body.password)
        except (PermissionError, ValueError) as exc:
            recent.append(now)
            failures[client_ip] = recent
            raise HTTPException(status_code=401, detail="Неверный логин или пароль") from exc

        failures.pop(client_ip, None)
        _set_auth_cookie(response, request, token)
        return {
            "ok": True,
            "authenticated": True,
            "token": token,
            "user": user,
        }

    @app.post("/api/auth/register")
    def auth_register(body: AuthRegisterIn, request: Request, response: Response):
        conn = request.app.state.conn
        with locked_conn(conn):
            caller = resolve_request_crm_user(conn, request)
            if is_auth_enforced():
                if caller is None:
                    raise HTTPException(
                        status_code=401, detail="Требуется авторизация администратора"
                    )
                if caller.get("role") != "admin":
                    raise HTTPException(
                        status_code=403,
                        detail="Только администратор может создавать пользователей",
                    )
            try:
                user, token = register_crm_user(
                    conn,
                    username=body.username,
                    password=body.password,
                    display_name=body.display_name,
                    role=body.role,
                )
            except FileExistsError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        if caller is None:
            _set_auth_cookie(response, request, token)
        return {
            "ok": True,
            "authenticated": True,
            "token": token,
            "user": user,
        }

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response):
        conn = request.app.state.conn
        with locked_conn(conn):
            for tok in _extract_candidate_tokens(request):
                logout_crm_token(conn, tok)
        response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
        return {"ok": True, "authenticated": False}
