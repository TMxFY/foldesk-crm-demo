from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any, TypedDict
import os
import re
import sqlite3
import threading
import time
import uuid

from app.runtime_config import is_ephemeral_runtime

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "crm.db"
OUTREACH_MEDIA_DIR = ROOT / "data" / "outreach_media"
INBOX_MEDIA_DIR = ROOT / "data" / "inbox_media"
CANONICAL_STEP3_IMAGE_URL = "/media/outreach/4fa85f083f9e2911.jpg"
_STATIC_KERMIT_PATH = ROOT / "app" / "static" / "outreach-kermit.jpg"

STATUSES = ("new", "talking", "waiting", "won", "lost", "unqualified")
NON_ACTIVE_LEAD_STATUSES = frozenset({"won", "lost", "unqualified"})
UNQUALIFIED_STATUS_ALIASES = frozenset(
    {
        "unqualified",
        "disqualified",
        "неквал",
        "неквалифицирован",
        "неквалифицированный",
        "нецелевой",
        "not qualified",
        "not_qualified",
        "dq",
        "junk",
        "spam",
    }
)
AIRTABLE_STAGE_KEYS = (
    "new",
    "talking",
    "call_scheduled",
    "waiting",
    "on_hold",
    "won",
    "lost",
    "unqualified",
)
DEFAULT_PIPELINE_STAGES = (
    ("new", "Лид", 1, "#94a3b8"),
    ("talking", "Разговор", 2, "#38bdf8"),
    ("waiting", "Ждём", 3, "#fbbf24"),
    ("won", "Выигран", 4, "#34d399"),
    ("lost", "Проигран", 5, "#f87171"),
    ("unqualified", "Неквал", 6, "#fb923c"),
)
AIRTABLE_PIPELINE_STAGES = (
    ("new", "Лид", 1, "#94a3b8"),
    ("talking", "Разговор", 2, "#38bdf8"),
    ("call_scheduled", "Созвон назначен", 3, "#a855f7"),
    ("waiting", "Ждём", 4, "#fbbf24"),
    ("on_hold", "На паузе", 5, "#64748b"),
    ("won", "Выигран", 6, "#34d399"),
    ("lost", "Проигран", 7, "#f87171"),
    ("unqualified", "Неквал", 8, "#fb923c"),
)
AIRTABLE_STATUS_TO_KEY = {
    "new": "new",
    "лид": "new",
    "in conversation": "talking",
    "talking": "talking",
    "разговор": "talking",
    "call scheduled": "call_scheduled",
    "call_scheduled": "call_scheduled",
    "созвон назначен": "call_scheduled",
    "offer sent": "waiting",
    "waiting": "waiting",
    "ждём": "waiting",
    "оффер отправлен": "waiting",
    "on hold": "on_hold",
    "on_hold": "on_hold",
    "на паузе": "on_hold",
    "signed": "won",
    "won": "won",
    "выигран": "won",
    "cancelled": "lost",
    "canceled": "lost",
    "lost": "lost",
    "проигран": "lost",
    "unqualified": "unqualified",
    "disqualified": "unqualified",
    "неквал": "unqualified",
    "неквалифицирован": "unqualified",
    "неквалифицированный": "unqualified",
    "нецелевой": "unqualified",
    "not qualified": "unqualified",
    "not_qualified": "unqualified",
    "dq": "unqualified",
    "junk": "unqualified",
    "spam": "unqualified",
    "contacted": "talking",
    "qualified": "waiting",
    "converted": "won",
}
KEY_TO_AIRTABLE_STATUS = {
    "new": "New",
    "talking": "In conversation",
    "call_scheduled": "Call scheduled",
    "waiting": "Offer sent",
    "on_hold": "On hold",
    "won": "Signed",
    "lost": "Cancelled",
    "unqualified": "Disqualified",
}
ACCOUNT_STATUSES = ("pending_code", "pending_password", "connected", "error")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def resolve_session(session_path: str) -> Path:
    path = Path(session_path)
    if not path.is_absolute():
        path = ROOT / path
    return path


def resolve_outreach_media(media_ref: str) -> Path | str:
    raw = str(media_ref or "").strip()
    if raw.startswith("/media/outreach/"):
        filename = Path(raw.removeprefix("/media/outreach/")).name
        local_path = OUTREACH_MEDIA_DIR / filename
        if local_path.exists():
            return local_path
        if filename in {"4fa85f083f9e2911.jpg", "e1750ab20e8fecdf.jpg", "outreach-kermit.jpg"} and _STATIC_KERMIT_PATH.exists():
            return _STATIC_KERMIT_PATH
    if raw.startswith(("http://", "https://")):
        return raw
    path = Path(raw)
    if path.is_absolute() and path.exists():
        return path
    rel_path = ROOT / raw
    if not path.is_absolute() and rel_path.exists():
        return rel_path
    return raw


def safe_int(value: Any, default: int | None = None) -> int | None:
    """Convert numeric values to int while safely rejecting None, bool, and malformed strings."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def unwrap_connection(conn: Any) -> sqlite3.Connection:
    """Return the underlying sqlite3.Connection for C-level APIs such as backup()."""
    raw = getattr(conn, "_conn", None)
    if isinstance(raw, sqlite3.Connection):
        return raw
    return conn


@contextmanager
def locked_raw_connection(conn: Any):
    """Acquire any per-connection lock and yield the underlying raw sqlite3.Connection."""
    with locked_conn(conn):
        yield unwrap_connection(conn)


_FALLBACK_CONN_LOCKS: dict[int, threading.RLock] = {}
_FALLBACK_CONN_LOCKS_GUARD = threading.Lock()


def conn_lock(conn: sqlite3.Connection | None) -> threading.RLock | None:
    if conn is None:
        return None
    lock = getattr(conn, "_lock", None)
    if lock is not None:
        return lock
    key = id(conn)
    with _FALLBACK_CONN_LOCKS_GUARD:
        lock = _FALLBACK_CONN_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _FALLBACK_CONN_LOCKS[key] = lock
        return lock


@contextmanager
def locked_conn(conn: sqlite3.Connection | None):
    lock = conn_lock(conn)
    if lock is None:
        yield conn
        return
    with lock:
        yield conn


_READ_ONLY_SQL_PREFIXES = ("select", "pragma", "explain", "begin")
_SQL_LEADING_COMMENT_RE = re.compile(r"^(?:\s+|--[^\n]*(?:\n|$)|/\*[\s\S]*?\*/)+")
_SQL_WRITE_KEYWORD_RE = re.compile(r"\b(?:insert|update|delete|replace|create|drop|alter|vacuum|reindex|attach|detach)\b", re.IGNORECASE)
_SQLITE_BUSY_SNAPSHOT_CODE = 517
_SQLITE_TRANSIENT_LOCK_CODES = frozenset({5, 6, 261, _SQLITE_BUSY_SNAPSHOT_CODE})


def _is_sqlite_busy_snapshot(exc: sqlite3.OperationalError) -> bool:
    ext_code = getattr(exc, "sqlite_errorcode", None)
    if ext_code is not None:
        return int(ext_code) in _SQLITE_TRANSIENT_LOCK_CODES
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_sqlite_locked_error(exc: sqlite3.OperationalError) -> bool:
    return _is_sqlite_busy_snapshot(exc)


def _sql_may_write(sql: str) -> bool:
    cleaned = _SQL_LEADING_COMMENT_RE.sub("", sql or "").lstrip()
    if not cleaned:
        return False
    low = cleaned.split(None, 1)[0].lower()
    if low == "with":
        return bool(_SQL_WRITE_KEYWORD_RE.search(cleaned))
    return low not in _READ_ONLY_SQL_PREFIXES


class ThreadSafeCursor(sqlite3.Cursor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._buffered_rows: list[Any] | None = None
        self._buf_pos: int = 0

    def _sync_write_flag(self, sql: str) -> None:
        conn = self.connection
        if getattr(conn, "_has_uncommitted_write", None) is None:
            return
        in_tx_after = sqlite3.Connection.in_transaction.__get__(conn, sqlite3.Connection)
        if not in_tx_after:
            conn._has_uncommitted_write = False
        elif _sql_may_write(sql):
            conn._has_uncommitted_write = True

    def _can_recover_busy_snapshot(self, exc: sqlite3.OperationalError) -> bool:
        if not _is_sqlite_busy_snapshot(exc):
            return False
        conn = self.connection
        explicit_depth = int(getattr(conn, "_explicit_tx_depth", 0) or 0)
        has_dirty_write = bool(getattr(conn, "_has_uncommitted_write", False))
        return explicit_depth == 0 and not has_dirty_write

    def execute(self, sql, parameters=()):
        with locked_conn(self.connection):
            self._buffered_rows = None
            self._buf_pos = 0
            conn = self.connection
            max_attempts = 8
            for attempt in range(max_attempts):
                try:
                    res = super().execute(sql, parameters)
                    self._sync_write_flag(sql)
                    if self.description is not None:
                        self._buffered_rows = super().fetchall()
                    return res
                except sqlite3.OperationalError as exc:
                    if attempt >= max_attempts - 1 or not self._can_recover_busy_snapshot(exc):
                        raise
                    if sqlite3.Connection.in_transaction.__get__(conn, sqlite3.Connection):
                        try:
                            sqlite3.Connection.rollback(conn)
                        except sqlite3.Error:
                            pass
                    time.sleep(min(0.8, 0.025 * (2**attempt)))
                    continue

    def executemany(self, sql, seq_of_parameters):
        with locked_conn(self.connection):
            self._buffered_rows = None
            self._buf_pos = 0
            conn = self.connection
            params_list = list(seq_of_parameters)
            max_attempts = 8
            for attempt in range(max_attempts):
                try:
                    res = super().executemany(sql, params_list)
                    self._sync_write_flag(sql)
                    return res
                except sqlite3.OperationalError as exc:
                    if attempt >= max_attempts - 1 or not self._can_recover_busy_snapshot(exc):
                        raise
                    if sqlite3.Connection.in_transaction.__get__(conn, sqlite3.Connection):
                        try:
                            sqlite3.Connection.rollback(conn)
                        except sqlite3.Error:
                            pass
                    time.sleep(min(0.8, 0.025 * (2**attempt)))
                    continue

    def executescript(self, sql_script):
        with locked_conn(self.connection):
            self._buffered_rows = None
            self._buf_pos = 0
            res = super().executescript(sql_script)
            self._sync_write_flag(sql_script)
            return res

    def fetchone(self):
        with locked_conn(self.connection):
            if self._buffered_rows is not None:
                if self._buf_pos >= len(self._buffered_rows):
                    return None
                row = self._buffered_rows[self._buf_pos]
                self._buf_pos += 1
                return row
            return super().fetchone()

    def fetchmany(self, size=None):
        with locked_conn(self.connection):
            if self._buffered_rows is not None:
                count = self.arraysize if size is None else int(size)
                if count <= 0 or self._buf_pos >= len(self._buffered_rows):
                    return []
                end = min(len(self._buffered_rows), self._buf_pos + count)
                chunk = self._buffered_rows[self._buf_pos : end]
                self._buf_pos = end
                return list(chunk)
            if size is None:
                return super().fetchmany()
            return super().fetchmany(size)

    def fetchall(self):
        with locked_conn(self.connection):
            if self._buffered_rows is not None:
                if self._buf_pos >= len(self._buffered_rows):
                    return []
                rest = self._buffered_rows[self._buf_pos :]
                self._buf_pos = len(self._buffered_rows)
                return list(rest)
            return super().fetchall()

    def __iter__(self):
        return self

    def __next__(self):
        with locked_conn(self.connection):
            if self._buffered_rows is not None:
                row = self.fetchone()
                if row is None:
                    raise StopIteration
                return row
            return super().__next__()

    def close(self):
        with locked_conn(self.connection):
            self._buffered_rows = None
            self._buf_pos = 0
            return super().close()


class ThreadSafeConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._lock = threading.RLock()
        self._explicit_tx_depth: int = 0
        self._has_uncommitted_write: bool = False
        self._table_cols_cache: dict[str, frozenset[str]] = {}
        self._db_file_path: str | None = None
        self._is_readonly_conn: bool = False

    @property
    def in_transaction(self):
        with self._lock:
            return super().in_transaction

    def cursor(self, factory=None):
        with self._lock:
            return super().cursor(ThreadSafeCursor if factory is None else factory)

    def execute(self, sql, parameters=()):
        with self._lock:
            return self.cursor().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        with self._lock:
            return self.cursor().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script):
        with self._lock:
            res = self.cursor().executescript(sql_script)
            if not super().in_transaction:
                self._has_uncommitted_write = False
            return res

    def commit(self):
        with self._lock:
            res = super().commit()
            if not super().in_transaction:
                self._has_uncommitted_write = False
            return res

    def rollback(self):
        with self._lock:
            res = super().rollback()
            if not super().in_transaction:
                self._has_uncommitted_write = False
            return res

    @contextmanager
    def transaction(self):
        with self._lock:
            self._explicit_tx_depth += 1
            try:
                if super().in_transaction:
                    sp_name = f"sp_{uuid.uuid4().hex[:12]}"
                    prev_dirty = self._has_uncommitted_write
                    super().execute(f"SAVEPOINT {sp_name}")
                    try:
                        yield self
                    except BaseException:
                        super().execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        super().execute(f"RELEASE SAVEPOINT {sp_name}")
                        self._has_uncommitted_write = prev_dirty and bool(super().in_transaction)
                        raise
                    else:
                        super().execute(f"RELEASE SAVEPOINT {sp_name}")
                else:
                    for _tx_try in range(6):
                        try:
                            super().execute("BEGIN IMMEDIATE")
                            break
                        except sqlite3.OperationalError as exc:
                            if _tx_try >= 5 or not _is_sqlite_busy_snapshot(exc):
                                raise
                            time.sleep(min(0.4, 0.02 * (2**_tx_try)))
                    try:
                        yield self
                    except BaseException:
                        if super().in_transaction:
                            super().rollback()
                        if not super().in_transaction:
                            self._has_uncommitted_write = False
                        raise
                    else:
                        if super().in_transaction:
                            super().commit()
                        if not super().in_transaction:
                            self._has_uncommitted_write = False
            finally:
                self._explicit_tx_depth = max(0, self._explicit_tx_depth - 1)

    def close(self):
        with self._lock:
            return super().close()

    def __enter__(self):
        self._lock.acquire()
        try:
            self._explicit_tx_depth += 1
            return super().__enter__()
        except BaseException:
            self._explicit_tx_depth = max(0, self._explicit_tx_depth - 1)
            self._lock.release()
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            if not super().in_transaction:
                self._has_uncommitted_write = False
            self._explicit_tx_depth = max(0, self._explicit_tx_depth - 1)
            self._lock.release()

    def backup(self, target, *, pages=-1, progress=None, name="main", sleep=0.25):
        with self._lock:
            if target is not None and target is not self:
                with locked_conn(target):
                    return super().backup(
                        target, pages=pages, progress=progress, name=name, sleep=sleep
                    )
            return super().backup(
                target, pages=pages, progress=progress, name=name, sleep=sleep
            )

    def iterdump(self, *args, **kwargs):
        with self._lock:
            return iter(list(super().iterdump(*args, **kwargs)))


_RO_THREAD_LOCAL = threading.local()
_RO_MAX_CONNS_PER_THREAD = 4
_SCHEMA_EPOCH = 0


def _apply_sqlite_perf_pragmas(conn: sqlite3.Connection, *, readonly: bool = False) -> None:
    for sql in (
        "PRAGMA cache_size = -65536",
        "PRAGMA mmap_size = 268435456",
        "PRAGMA temp_store = MEMORY",
    ):
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            pass
    if readonly:
        try:
            conn.execute("PRAGMA query_only = ON")
        except sqlite3.OperationalError:
            pass


def connect(db_path=None) -> sqlite3.Connection:
    raw = str(db_path or "").strip()
    is_memory = raw == ":memory:" or "mode=memory" in raw
    target = raw if is_memory else Path(db_path) if db_path else DEFAULT_DB
    if not is_memory:
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        target,
        check_same_thread=False,
        timeout=30.0,
        factory=ThreadSafeConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    if not is_memory:
        try:
            conn._db_file_path = str(Path(target).resolve())
        except OSError:
            conn._db_file_path = str(target)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.OperationalError:
            pass
        _apply_sqlite_perf_pragmas(conn, readonly=False)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    resolved = Path(db_path).resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(
        uri,
        uri=True,
        check_same_thread=False,
        timeout=10.0,
        factory=ThreadSafeConnection,
    )
    conn.row_factory = sqlite3.Row
    conn._db_file_path = str(resolved)
    conn._is_readonly_conn = True
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
    except sqlite3.OperationalError:
        pass
    _apply_sqlite_perf_pragmas(conn, readonly=True)
    return conn


def get_thread_readonly_conn(db_path: str | Path) -> sqlite3.Connection:
    resolved = Path(db_path).resolve()
    key = str(resolved)
    st = os.stat(resolved)
    inode_sig = (st.st_dev, st.st_ino)
    cache: dict[str, tuple[tuple[int, int], sqlite3.Connection]] | None = getattr(
        _RO_THREAD_LOCAL, "conns", None
    )
    if cache is None:
        cache = {}
        _RO_THREAD_LOCAL.conns = cache
    entry = cache.get(key)
    if entry is not None:
        prev_sig, existing = entry
        if prev_sig == inode_sig:
            try:
                existing.execute("SELECT 1")
                cache[key] = cache.pop(key)
                return existing
            except sqlite3.Error:
                pass
        try:
            existing.close()
        except Exception:
            pass
        cache.pop(key, None)
    while len(cache) >= _RO_MAX_CONNS_PER_THREAD:
        oldest_key = next(iter(cache))
        _, oldest_conn = cache.pop(oldest_key)
        try:
            oldest_conn.close()
        except Exception:
            pass
    conn = connect_readonly(resolved)
    cache[key] = (inode_sig, conn)
    return conn


def get_table_columns(conn: sqlite3.Connection, table: str) -> frozenset[str]:
    epoch = _SCHEMA_EPOCH
    cache = getattr(conn, "_table_cols_cache", None)
    if isinstance(cache, dict):
        cached = cache.get(table)
        if (
            isinstance(cached, tuple)
            and len(cached) == 2
            and cached[0] == epoch
            and isinstance(cached[1], frozenset)
        ):
            return cached[1]
    cols = frozenset(row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall())
    if cols and isinstance(cache, dict):
        cache[table] = (epoch, cols)
    return cols


def _ensure_column(conn: sqlite3.Connection, table: str, name: str, ddl: str) -> None:
    global _SCHEMA_EPOCH
    have = get_table_columns(conn, table)
    if name not in have:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        _SCHEMA_EPOCH += 1
        cache = getattr(conn, "_table_cols_cache", None)
        if isinstance(cache, dict):
            cache.pop(table, None)
        for attr in ("_ai_inbox_cols_ready", "_v7_schema_ready"):
            if hasattr(conn, attr):
                try:
                    setattr(conn, attr, False)
                except Exception:
                    pass


_add_column_if_missing = _ensure_column


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT NOT NULL,
            session_path TEXT NOT NULL,
            status TEXT NOT NULL CHECK (
                status IN ('pending_code', 'pending_password', 'connected', 'error')
            ),
            phone_code_hash TEXT,
            telegram_user_id INTEGER,
            telegram_username TEXT,
            telegram_name TEXT,
            created_at TEXT NOT NULL,
            health TEXT CHECK (
                health IS NULL
                OR health IN ('active', 'offline', 'unauthorized', 'banned', 'frozen')
            ),
            last_error TEXT,
            updated_at TEXT,
            daily_limit INTEGER NOT NULL DEFAULT 20,
            sent_today INTEGER NOT NULL DEFAULT 0,
            sent_date TEXT,
            proxy_url TEXT,
            access_scope TEXT NOT NULL DEFAULT 'workspace',
            provider TEXT NOT NULL DEFAULT 'telegram',
            wa_jid TEXT,
            pairing_code TEXT,
            qr_code TEXT,
            session_blob BLOB,
            session_string TEXT
        );

        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER,
            telegram_user_id INTEGER,
            username TEXT,
            name TEXT,
            phone TEXT,
            status TEXT NOT NULL DEFAULT 'new',
            note TEXT,
            next_step TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            description TEXT,
            email TEXT,
            url TEXT,
            dialog_id INTEGER,
            provider TEXT NOT NULL DEFAULT 'telegram',
            amount INTEGER NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'USD',
            FOREIGN KEY (account_id) REFERENCES accounts(id)
        );

        CREATE UNIQUE INDEX IF NOT EXISTS leads_account_tg_unique
            ON leads(account_id, telegram_user_id)
            WHERE telegram_user_id IS NOT NULL;

        -- NULL account_id в составном индексе не совпадают между собой.
        CREATE UNIQUE INDEX IF NOT EXISTS leads_null_account_tg_unique
            ON leads(telegram_user_id)
            WHERE account_id IS NULL AND telegram_user_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER NOT NULL,
            due_at TEXT NOT NULL,
            text TEXT NOT NULL,
            done_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (lead_id) REFERENCES leads(id)
        );

        CREATE TABLE IF NOT EXISTS dialogs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            peer_type TEXT NOT NULL DEFAULT 'user' CHECK (
                peer_type IN ('user', 'chat', 'channel')
            ),
            peer_id INTEGER NOT NULL,
            username TEXT,
            title TEXT,
            is_group INTEGER NOT NULL DEFAULT 0 CHECK (is_group IN (0, 1)),
            unread_count INTEGER NOT NULL DEFAULT 0 CHECK (unread_count >= 0),
            last_message_at TEXT,
            last_message_preview TEXT,
            last_from_peer INTEGER NOT NULL DEFAULT 0 CHECK (last_from_peer IN (0, 1)),
            muted INTEGER NOT NULL DEFAULT 0 CHECK (muted IN (0, 1)),
            lead_id INTEGER,
            provider TEXT NOT NULL DEFAULT 'telegram',
            phone TEXT,
            last_read_at TEXT,
            read_inbox_max_id INTEGER DEFAULT 0,
            reply_turn_seq INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (account_id, peer_type, peer_id),
            FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE,
            FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dialog_id INTEGER NOT NULL,
            telegram_message_id INTEGER NOT NULL,
            external_message_id TEXT,
            direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
            text TEXT,
            media_url TEXT,
            media_type TEXT,
            media_mime TEXT,
            media_filename TEXT,
            media_duration INTEGER,
            entities_json TEXT,
            formatted_html TEXT,
            edited_at TEXT,
            sent_at TEXT NOT NULL,
            reply_to_telegram_message_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (dialog_id, telegram_message_id),
            FOREIGN KEY (dialog_id) REFERENCES dialogs(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS bot_reply_notifications (
            bot_message_id INTEGER NOT NULL,
            chat_id TEXT NOT NULL,
            dialog_id INTEGER,
            lead_id INTEGER,
            account_id INTEGER,
            peer_id INTEGER,
            lead_handle TEXT,
            account_handle TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (chat_id, bot_message_id)
        );

        CREATE TABLE IF NOT EXISTS bot_reply_drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dialog_id INTEGER NOT NULL,
            lead_id INTEGER,
            variant_index INTEGER NOT NULL,
            mode TEXT NOT NULL,
            draft_text TEXT NOT NULL,
            why_short TEXT,
            matched_qa_ids TEXT,
            created_at TEXT NOT NULL,
            used_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_bot_reply_drafts_dialog ON bot_reply_drafts(dialog_id, created_at);

        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            body TEXT NOT NULL CHECK (length(trim(body)) > 0),
            source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'forwarded')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS notes_lead_created ON notes(lead_id, created_at);

        -- Checkbox only. Dated follow-ups stay in reminders; tasks has no due_at.
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            title TEXT NOT NULL CHECK (length(trim(title)) > 0),
            done_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS tasks_lead_done ON tasks(lead_id, done_at);

        CREATE TABLE IF NOT EXISTS property_defs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            object_type TEXT NOT NULL CHECK (object_type IN ('lead', 'account')),
            key TEXT NOT NULL,
            name TEXT NOT NULL,
            type TEXT NOT NULL CHECK (
                type IN (
                    'text', 'textarea', 'single_select', 'multi_select',
                    'url', 'email', 'tel', 'amount'
                )
            ),
            options_json TEXT NOT NULL DEFAULT '[]',
            required INTEGER NOT NULL DEFAULT 0 CHECK (required IN (0, 1)),
            position INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (object_type, key)
        );

        CREATE INDEX IF NOT EXISTS property_defs_object ON property_defs(object_type, position);

        CREATE TABLE IF NOT EXISTS property_values (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            property_id INTEGER NOT NULL REFERENCES property_defs(id) ON DELETE CASCADE,
            lead_id INTEGER REFERENCES leads(id) ON DELETE CASCADE,
            account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
            value_text TEXT,
            value_int INTEGER,
            currency TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK (
                (lead_id IS NOT NULL AND account_id IS NULL)
                OR (lead_id IS NULL AND account_id IS NOT NULL)
            )
        );

        CREATE INDEX IF NOT EXISTS property_values_property ON property_values(property_id);
        CREATE INDEX IF NOT EXISTS property_values_lead ON property_values(lead_id);
        CREATE INDEX IF NOT EXISTS property_values_account ON property_values(account_id);

        CREATE UNIQUE INDEX IF NOT EXISTS property_values_one_lead
            ON property_values(property_id, lead_id)
            WHERE lead_id IS NOT NULL;

        CREATE UNIQUE INDEX IF NOT EXISTS property_values_one_account
            ON property_values(property_id, account_id)
            WHERE account_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS operator_session (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            logged_in INTEGER NOT NULL DEFAULT 0 CHECK (logged_in IN (0, 1)),
            chat_id TEXT,
            logged_in_at TEXT
        );

        CREATE TABLE IF NOT EXISTS folders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            telegram_folder_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            sync_enabled INTEGER NOT NULL DEFAULT 0 CHECK (sync_enabled IN (0, 1)),
            blocked_reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (account_id, telegram_folder_id)
        );

        -- getUpdates без offset отдаёт тот же update_id снова. Одна строка — одна заметка.
        CREATE TABLE IF NOT EXISTS bot_seen_updates (
            update_id INTEGER PRIMARY KEY,
            lead_id INTEGER,
            note_id INTEGER
        );

        -- Один локальный оператор. Повтор того же имени обновляет строку, не плодит вторую.
        CREATE TABLE IF NOT EXISTS saved_views (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            status TEXT,
            folder_id INTEGER,
            created_at TEXT NOT NULL
        );

        CREATE UNIQUE INDEX IF NOT EXISTS saved_views_name ON saved_views(name);

        CREATE TABLE IF NOT EXISTS campaigns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
            account_ids_json TEXT,
            csv_headers_json TEXT,
            daily_limit INTEGER NOT NULL DEFAULT 20 CHECK (daily_limit >= 1 AND daily_limit <= 500),
            status TEXT NOT NULL DEFAULT 'draft' CHECK (
                status IN ('draft', 'running', 'paused', 'completed')
            ),
            leadgen_enabled INTEGER NOT NULL DEFAULT 0,
            leadgen_daily_quota INTEGER NOT NULL DEFAULT 20,
            leadgen_sources_json TEXT NOT NULL DEFAULT '[]',
            segment TEXT DEFAULT 'b2b',
            language TEXT DEFAULT 'en',
            copy_profile TEXT DEFAULT 'default',
            exclude_from_airtable INTEGER DEFAULT 0,
            custom_step_templates_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS campaign_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
            step_order INTEGER NOT NULL CHECK (step_order >= 1),
            delay_hours INTEGER NOT NULL DEFAULT 0 CHECK (delay_hours >= 0),
            template_text TEXT NOT NULL,
            image_url TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (campaign_id, step_order)
        );

        CREATE TABLE IF NOT EXISTS campaign_recipients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
            lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
            assigned_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
            sent_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
            telegram_user_id INTEGER,
            username TEXT,
            name TEXT,
            phone TEXT,
            company TEXT,
            note TEXT,
            website TEXT,
            category TEXT,
            their_angle TEXT,
            our_angle TEXT,
            hook TEXT,
            step1_text TEXT,
            step2_text TEXT,
            step3_text TEXT,
            extra_json TEXT,
            current_step INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending', 'in_progress', 'completed', 'replied', 'failed')
            ),
            last_sent_at TEXT,
            error_text TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS campaign_recipients_campaign ON campaign_recipients(campaign_id, status);

        CREATE TABLE IF NOT EXISTS outreach_schedule (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            timezone TEXT NOT NULL DEFAULT 'UTC',
            days_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS kv_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS snippets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shortcut TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS pipeline_stages (
            key TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            position INTEGER NOT NULL,
            color TEXT
        );

        CREATE TABLE IF NOT EXISTS lead_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            title TEXT NOT NULL,
            meta_json TEXT,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS lead_events_lead_created ON lead_events(lead_id, created_at);

        CREATE TABLE IF NOT EXISTS calendar_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            event_type TEXT NOT NULL DEFAULT 'call',
            start_at TEXT NOT NULL,
            end_at TEXT,
            all_day INTEGER NOT NULL DEFAULT 0 CHECK (all_day IN (0, 1)),
            lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
            meet_link TEXT,
            notes TEXT,
            status TEXT NOT NULL DEFAULT 'scheduled' CHECK (
                status IN ('scheduled', 'completed', 'cancelled')
            ),
            source TEXT NOT NULL DEFAULT 'crm',
            external_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS calendar_events_start ON calendar_events(start_at);
        CREATE INDEX IF NOT EXISTS calendar_events_lead ON calendar_events(lead_id);
        CREATE UNIQUE INDEX IF NOT EXISTS calendar_events_ext_unique
            ON calendar_events(source, external_id)
            WHERE external_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS crm_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            display_name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'operator',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS crm_auth_sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES crm_users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS peer_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            peer_id INTEGER NOT NULL,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            phone TEXT,
            bio TEXT,
            status_text TEXT,
            is_premium INTEGER NOT NULL DEFAULT 0 CHECK (is_premium IN (0, 1)),
            is_verified INTEGER NOT NULL DEFAULT 0 CHECK (is_verified IN (0, 1)),
            is_scam INTEGER NOT NULL DEFAULT 0 CHECK (is_scam IN (0, 1)),
            is_fake INTEGER NOT NULL DEFAULT 0 CHECK (is_fake IN (0, 1)),
            is_bot INTEGER NOT NULL DEFAULT 0 CHECK (is_bot IN (0, 1)),
            common_chats_count INTEGER DEFAULT 0,
            personal_channel TEXT,
            fetched_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (account_id, peer_id)
        );

        CREATE INDEX IF NOT EXISTS idx_peer_profiles_peer ON peer_profiles(peer_id);

        CREATE TABLE IF NOT EXISTS enrichment_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day TEXT NOT NULL,
            provider TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            lead_key TEXT NOT NULL,
            cost_usd REAL NOT NULL,
            hit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_enrichment_ledger_day_provider
            ON enrichment_ledger(day, provider);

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

        CREATE INDEX IF NOT EXISTS idx_notifications_target
            ON notifications(user_target, read_at, created_at);

        CREATE TABLE IF NOT EXISTS dialog_presence (
            dialog_id INTEGER PRIMARY KEY,
            user_name TEXT NOT NULL,
            action TEXT NOT NULL DEFAULT 'viewing',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS companies (
            domain TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            vertical TEXT NOT NULL DEFAULT '',
            geo TEXT NOT NULL DEFAULT '',
            freshness_passed INTEGER NOT NULL DEFAULT 0,
            freshness_json TEXT NOT NULL DEFAULT '{}',
            organic_gap_json TEXT NOT NULL DEFAULT '{}',
            budget_proof TEXT NOT NULL DEFAULT '',
            active_dm_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        );

        CREATE INDEX IF NOT EXISTS idx_companies_freshness
            ON companies(freshness_passed, active_dm_count);

        CREATE TABLE IF NOT EXISTS whatsapp_number_cache (
            phone_e164 TEXT PRIMARY KEY,
            exists_on_wa INTEGER NOT NULL,
            wa_jid TEXT,
            checked_at TEXT NOT NULL,
            source_session TEXT
        );
        """
    )
    _migrate(conn)
    has_msgs = conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone()
    if has_msgs is not None:
        from app.inbox import repair_dialog_last_from_peer_drift

        repair_dialog_last_from_peer_drift(conn, commit=True)


def _migrate_legacy_leads_status_check(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'leads'"
    ).fetchone()
    if not row or not row[0] or "status IN (" not in str(row[0]):
        return
    cols = [r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()]
    col_list = ", ".join(cols)
    if conn.in_transaction:
        conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute(
            """
            CREATE TABLE leads__new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                telegram_user_id INTEGER,
                username TEXT,
                name TEXT,
                phone TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                note TEXT,
                next_step TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                description TEXT,
                email TEXT,
                url TEXT,
                dialog_id INTEGER,
                provider TEXT NOT NULL DEFAULT 'telegram',
                folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
                amount INTEGER NOT NULL DEFAULT 0,
                currency TEXT NOT NULL DEFAULT 'USD',
                company TEXT,
                niche TEXT,
                offer_type TEXT,
                offer_details TEXT,
                monthly_value INTEGER NOT NULL DEFAULT 0,
                lead_source TEXT,
                next_follow_up TEXT,
                last_contacted TEXT,
                airtable_record_id TEXT,
                airtable_status TEXT,
                airtable_synced_at TEXT,
                FOREIGN KEY (account_id) REFERENCES accounts(id)
            )
            """
        )
        conn.execute(f"INSERT INTO leads__new ({col_list}) SELECT {col_list} FROM leads")
        conn.execute("DROP TABLE leads")
        conn.execute("ALTER TABLE leads__new RENAME TO leads")
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS leads_account_tg_unique
                ON leads(account_id, telegram_user_id)
                WHERE telegram_user_id IS NOT NULL
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS leads_null_account_tg_unique
                ON leads(telegram_user_id)
                WHERE account_id IS NULL AND telegram_user_id IS NOT NULL
            """
        )
        conn.commit()
    finally:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")


def _migrate(conn: sqlite3.Connection) -> None:
    _ensure_column(conn, "leads", "description", "TEXT")
    _ensure_column(conn, "leads", "email", "TEXT")
    _ensure_column(conn, "leads", "url", "TEXT")
    _ensure_column(conn, "leads", "folder_id", "INTEGER REFERENCES folders(id) ON DELETE SET NULL")
    _ensure_column(conn, "leads", "dialog_id", "INTEGER")
    _ensure_column(conn, "leads", "provider", "TEXT NOT NULL DEFAULT 'telegram'")
    _ensure_column(conn, "leads", "amount", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "leads", "currency", "TEXT NOT NULL DEFAULT 'USD'")
    _ensure_column(conn, "leads", "company", "TEXT")
    _ensure_column(conn, "leads", "niche", "TEXT")
    _ensure_column(conn, "leads", "offer_type", "TEXT")
    _ensure_column(conn, "leads", "offer_details", "TEXT")
    _ensure_column(conn, "leads", "monthly_value", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "leads", "lead_source", "TEXT")
    _ensure_column(conn, "leads", "next_follow_up", "TEXT")
    _ensure_column(conn, "leads", "last_contacted", "TEXT")
    _ensure_column(conn, "leads", "airtable_record_id", "TEXT")
    _ensure_column(conn, "leads", "airtable_status", "TEXT")
    _ensure_column(conn, "leads", "airtable_synced_at", "TEXT")
    _migrate_legacy_leads_status_check(conn)
    _ensure_column(conn, "leads", "segment", "TEXT DEFAULT 'b2b'")
    _ensure_column(conn, "leads", "language", "TEXT DEFAULT 'en'")
    _ensure_column(conn, "leads", "exclude_from_airtable", "INTEGER DEFAULT 0")
    _ensure_column(conn, "leads", "company_domain", "TEXT")
    _ensure_column(conn, "leads", "dm_slot", "TEXT")
    _ensure_column(conn, "leads", "email_verif_status", "TEXT")
    _ensure_column(conn, "leads", "online_score", "INTEGER")
    _ensure_column(conn, "leads", "online_tier", "TEXT")
    _ensure_column(conn, "leads", "activity_json", "TEXT")
    _ensure_column(conn, "leads", "contacts_json", "TEXT")
    _ensure_column(conn, "leads", "best_channel", "TEXT")
    _ensure_column(conn, "leads", "whatsapp_verif_json", "TEXT")
    _ensure_column(conn, "leads", "pool_usd", "INTEGER")
    _ensure_column(conn, "leads", "secondary_contact_json", "TEXT")
    _ensure_column(conn, "leads", "manual_action_url", "TEXT")
    _ensure_column(conn, "leads", "manual_draft_text", "TEXT")
    _ensure_column(conn, "leads", "video_status", "TEXT DEFAULT 'none'")
    _ensure_column(conn, "leads", "videos_sent_at", "TEXT")
    _ensure_column(conn, "leads", "who_is_summary", "TEXT")
    _ensure_column(conn, "leads", "snooze_until", "TEXT")
    _ensure_column(conn, "leads", "snooze_cancel_on_reply", "INTEGER DEFAULT 1")
    _ensure_column(conn, "accounts", "health", "TEXT")
    _ensure_column(conn, "accounts", "last_error", "TEXT")
    _ensure_column(conn, "accounts", "updated_at", "TEXT")
    _ensure_column(conn, "accounts", "daily_limit", "INTEGER NOT NULL DEFAULT 20")
    _ensure_column(conn, "accounts", "sent_today", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "accounts", "sent_date", "TEXT")
    _ensure_column(conn, "accounts", "proxy_url", "TEXT")
    _ensure_column(conn, "accounts", "access_scope", "TEXT NOT NULL DEFAULT 'workspace'")
    _ensure_column(conn, "accounts", "provider", "TEXT NOT NULL DEFAULT 'telegram'")
    _ensure_column(conn, "accounts", "wa_jid", "TEXT")
    _ensure_column(conn, "accounts", "pairing_code", "TEXT")
    _ensure_column(conn, "accounts", "qr_code", "TEXT")
    _ensure_column(conn, "accounts", "session_blob", "BLOB")
    _ensure_column(conn, "accounts", "session_string", "TEXT")
    _ensure_column(conn, "accounts", "api_id", "INTEGER")
    _ensure_column(conn, "accounts", "api_hash", "TEXT")
    _ensure_column(conn, "accounts", "device_model", "TEXT")
    _ensure_column(conn, "accounts", "system_version", "TEXT")
    _ensure_column(conn, "accounts", "app_version", "TEXT")
    _ensure_column(conn, "accounts", "lang_code", "TEXT")
    _ensure_column(conn, "accounts", "system_lang_code", "TEXT")
    _ensure_column(conn, "dialogs", "provider", "TEXT NOT NULL DEFAULT 'telegram'")
    _ensure_column(conn, "dialogs", "phone", "TEXT")
    _ensure_column(conn, "dialogs", "last_read_at", "TEXT")
    _ensure_column(conn, "dialogs", "read_inbox_max_id", "INTEGER DEFAULT 0")
    _ensure_column(conn, "dialogs", "reply_turn_seq", "INTEGER DEFAULT 0")
    _ensure_column(conn, "dialogs", "is_pinned_chat", "INTEGER DEFAULT 0")
    _ensure_column(conn, "dialogs", "archived", "INTEGER DEFAULT 0")
    _ensure_column(conn, "messages", "external_message_id", "TEXT")
    _ensure_column(conn, "messages", "media_url", "TEXT")
    _ensure_column(conn, "messages", "media_type", "TEXT")
    _ensure_column(conn, "messages", "media_mime", "TEXT")
    _ensure_column(conn, "messages", "media_filename", "TEXT")
    _ensure_column(conn, "messages", "media_duration", "INTEGER")
    _ensure_column(conn, "messages", "entities_json", "TEXT")
    _ensure_column(conn, "messages", "formatted_html", "TEXT")
    _ensure_column(conn, "messages", "edited_at", "TEXT")
    _ensure_column(conn, "messages", "transcript_text", "TEXT")
    _ensure_column(conn, "messages", "transcript_status", "TEXT")
    _ensure_column(conn, "messages", "transcript_engine", "TEXT")
    _ensure_column(conn, "messages", "reactions_json", "TEXT")
    _ensure_column(conn, "messages", "deleted_at", "TEXT")
    _ensure_column(conn, "messages", "deleted_by", "TEXT")
    _ensure_column(conn, "messages", "is_pinned", "INTEGER DEFAULT 0")
    from app.digest import (
        ensure_bot_reply_drafts_table,
        ensure_bot_reply_notifications_table,
        ensure_dialog_notify_columns,
    )

    ensure_dialog_notify_columns(conn)
    ensure_bot_reply_notifications_table(conn)
    ensure_bot_reply_drafts_table(conn)
    _ensure_column(conn, "campaigns", "account_ids_json", "TEXT")
    _ensure_column(conn, "campaigns", "csv_headers_json", "TEXT")
    _ensure_column(conn, "campaigns", "leadgen_enabled", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "campaigns", "leadgen_daily_quota", "INTEGER NOT NULL DEFAULT 20")
    _ensure_column(conn, "campaigns", "leadgen_sources_json", "TEXT NOT NULL DEFAULT '[]'")
    _ensure_column(conn, "campaigns", "segment", "TEXT DEFAULT 'b2b'")
    _ensure_column(conn, "campaigns", "language", "TEXT DEFAULT 'en'")
    _ensure_column(conn, "campaigns", "copy_profile", "TEXT DEFAULT 'default'")
    _ensure_column(conn, "campaigns", "exclude_from_airtable", "INTEGER DEFAULT 0")
    _ensure_column(conn, "campaigns", "custom_step_templates_json", "TEXT")
    ensure_enrichment_ledger_table(conn)
    _ensure_column(conn, "campaign_steps", "image_url", "TEXT")
    _ensure_column(
        conn,
        "campaign_recipients",
        "assigned_account_id",
        "INTEGER REFERENCES accounts(id) ON DELETE SET NULL",
    )
    _ensure_column(
        conn,
        "campaign_recipients",
        "sent_account_id",
        "INTEGER REFERENCES accounts(id) ON DELETE SET NULL",
    )
    _ensure_column(conn, "campaign_recipients", "website", "TEXT")
    _ensure_column(conn, "campaign_recipients", "category", "TEXT")
    _ensure_column(conn, "campaign_recipients", "their_angle", "TEXT")
    _ensure_column(conn, "campaign_recipients", "our_angle", "TEXT")
    _ensure_column(conn, "campaign_recipients", "hook", "TEXT")
    _ensure_column(conn, "campaign_recipients", "step1_text", "TEXT")
    _ensure_column(conn, "campaign_recipients", "step2_text", "TEXT")
    _ensure_column(conn, "campaign_recipients", "step3_text", "TEXT")
    _ensure_column(conn, "campaign_recipients", "extra_json", "TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pipeline_stages (
            key TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            position INTEGER NOT NULL,
            color TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS calendar_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            event_type TEXT NOT NULL DEFAULT 'call',
            start_at TEXT NOT NULL,
            end_at TEXT,
            all_day INTEGER NOT NULL DEFAULT 0 CHECK (all_day IN (0, 1)),
            lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
            meet_link TEXT,
            notes TEXT,
            status TEXT NOT NULL DEFAULT 'scheduled' CHECK (
                status IN ('scheduled', 'completed', 'cancelled')
            ),
            source TEXT NOT NULL DEFAULT 'crm',
            external_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS calendar_events_start ON calendar_events(start_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS calendar_events_lead ON calendar_events(lead_id)")
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS calendar_events_ext_unique
            ON calendar_events(source, external_id)
            WHERE external_id IS NOT NULL
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS leads_airtable_rec ON leads(airtable_record_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS crm_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            display_name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'operator',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS crm_auth_sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES crm_users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
        """
    )
    from app.crm_auth import ensure_default_crm_users

    ensure_default_crm_users(conn)
    _ensure_default_pipeline_stages(conn)
    if not getattr(conn, "_is_readonly_conn", False):
        _dq_ph = ", ".join("?" for _ in UNQUALIFIED_STATUS_ALIASES)
        conn.execute(
            f"""
            UPDATE leads
            SET status = 'unqualified',
                airtable_status = COALESCE(NULLIF(trim(airtable_status), ''), 'Disqualified')
            WHERE lower(trim(COALESCE(status, ''))) IN ({_dq_ph})
            """,
            sorted(UNQUALIFIED_STATUS_ALIASES),
        )
    conn.execute("CREATE INDEX IF NOT EXISTS accounts_health ON accounts(health)")
    conn.execute("CREATE INDEX IF NOT EXISTS leads_folder ON leads(folder_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_company_domain ON leads(company_domain)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS companies (
            domain TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            vertical TEXT NOT NULL DEFAULT '',
            geo TEXT NOT NULL DEFAULT '',
            freshness_passed INTEGER NOT NULL DEFAULT 0,
            freshness_json TEXT NOT NULL DEFAULT '{}',
            organic_gap_json TEXT NOT NULL DEFAULT '{}',
            budget_proof TEXT NOT NULL DEFAULT '',
            active_dm_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_companies_freshness ON companies(freshness_passed, active_dm_count)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS whatsapp_number_cache (
            phone_e164 TEXT PRIMARY KEY,
            exists_on_wa INTEGER NOT NULL,
            wa_jid TEXT,
            checked_at TEXT NOT NULL,
            source_session TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_peer ON dialogs(peer_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_lead ON dialogs(lead_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_uname ON dialogs(username COLLATE NOCASE)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_user_lead ON dialogs(lead_id) WHERE peer_type = 'user'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_user_peer ON dialogs(peer_id) WHERE peer_type = 'user'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_user_uname ON dialogs(lower(username)) WHERE peer_type = 'user' AND username IS NOT NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogs_user_phone ON dialogs(phone) WHERE peer_type = 'user' AND phone IS NOT NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_dlg_dir ON messages(dialog_id, direction, sent_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_rec_camp ON campaign_recipients(campaign_id, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_rec_sent_acc ON campaign_recipients(sent_account_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_rec_lead ON campaign_recipients(lead_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_rec_tg ON campaign_recipients(telegram_user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_rec_uname ON campaign_recipients(username COLLATE NOCASE)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_rec_lower_uname_nn ON campaign_recipients(lower(username)) WHERE username IS NOT NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_rec_phone_nn ON campaign_recipients(phone) WHERE phone IS NOT NULL")
    snippets_count = conn.execute("SELECT COUNT(*) FROM snippets").fetchone()[0]
    if snippets_count == 0:
        user_mod = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'snippets_user_modified'"
        ).fetchone()
        if user_mod is None:
            from app.snippets import seed_default_snippets

            seed_default_snippets(conn)
    media_snippets_count = conn.execute("SELECT COUNT(*) FROM media_snippets").fetchone()[0]
    if media_snippets_count == 0:
        seed_default_media_snippets(conn)
    if not is_ephemeral_runtime():
        dead_sessions_fixed = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'purge_dead_tg_sessions_v1'"
        ).fetchone()
        if dead_sessions_fixed is None:
            now_ts = utc_now()
            conn.execute(
                """
                UPDATE accounts
                SET health = 'unauthorized',
                    status = 'error',
                    last_error = 'AUTH_KEY_DUPLICATED: переподключите сессию'
                WHERE id IN (11, 12)
                  AND telegram_username IN ('saburowe', 'HeatherLopez478')
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('purge_dead_tg_sessions_v1', '1', ?)",
                (now_ts,),
            )
        legacy_outreach_fixed = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'freeze_legacy_1300_and_scrub_creatoros_v1'"
        ).fetchone()
        if legacy_outreach_fixed is None:
            apply_legacy_outreach_cleanup(conn)
        step1_truncation_fixed = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'repair_truncated_step1_and_freeze_yesterday_v2'"
        ).fetchone()
        if step1_truncation_fixed is None:
            apply_outreach_step1_repair_v2(conn)
        offline_junk_purged = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'purge_offline_non_icp_contacts_v3'"
        ).fetchone()
        if offline_junk_purged is None:
            apply_purge_offline_non_icp_v3(conn)
        vlad_canonical_v4 = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'canonical_vlad_outreach_v4'"
        ).fetchone()
        if vlad_canonical_v4 is None:
            apply_canonical_vlad_outreach_v4(conn)
        vlad_canonical_v5 = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'canonical_vlad_outreach_v5'"
        ).fetchone()
        if vlad_canonical_v5 is None:
            apply_canonical_vlad_outreach_v5(conn)
        from app.digest import heal_reply_notifications

        heal_reply_notifications(conn)
        false_alerts_healed_v1 = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'purge_false_reply_notifications_v1'"
        ).fetchone()
        if false_alerts_healed_v1 is None:
            conn.execute(
                "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('purge_false_reply_notifications_v1', '1', ?)",
                (utc_now(),),
            )
        vac_disabled_v6 = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'disable_vacancy_outreach_v6'"
        ).fetchone()
        if vac_disabled_v6 is None:
            apply_disable_vacancy_outreach_v6(conn)
        inbox_strict_v11 = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'inbox_strict_clients_hygiene_v11'"
        ).fetchone()
        if inbox_strict_v11 is None:
            apply_inbox_strict_clients_hygiene_v11(conn)
    sniper_cleanup_v7 = conn.execute(
        "SELECT 1 FROM kv_settings WHERE key = 'sniper_icp_cleanup_v7'"
    ).fetchone()
    if sniper_cleanup_v7 is None:
        apply_sniper_icp_cleanup_v7(conn)
    ofm_veins_v8 = conn.execute(
        "SELECT 1 FROM kv_settings WHERE key = 'ofm_and_top_veins_v8'"
    ).fetchone()
    if ofm_veins_v8 is None:
        apply_ofm_and_top_veins_v8(conn)
    wa_d2c_v9 = conn.execute(
        "SELECT 1 FROM kv_settings WHERE key = 'whatsapp_d2c_and_fb_groups_v9'"
    ).fetchone()
    if wa_d2c_v9 is None:
        apply_whatsapp_d2c_and_fb_groups_v9(conn)
    zero_fake_v10 = conn.execute(
        "SELECT 1 FROM kv_settings WHERE key = 'zero_fake_wa_antiban_v10'"
    ).fetchone()
    if zero_fake_v10 is None:
        apply_zero_fake_wa_antiban_v10(conn)
    conn.commit()


def apply_legacy_outreach_cleanup(conn: sqlite3.Connection) -> dict:
    import json
    import re

    now_ts = utc_now()
    creatoros_re = re.compile(r"\bCreatorOS\b", re.IGNORECASE)

    # 1. Close all legacy in_progress/failed step>=1 recipients (sent before 2026-11-10, mis-sent step>=2 on 2026-11-10, or orphaned on dead/missing accounts)
    legacy_ids = [
        int(r[0])
        for r in conn.execute(
            """
            SELECT id FROM campaign_recipients
            WHERE (
                status = 'in_progress'
                OR (status = 'failed' AND COALESCE(current_step, 0) >= 1)
            )
              AND (
                  last_sent_at IS NULL
                  OR last_sent_at < '2026-11-10'
                  OR (COALESCE(current_step, 0) >= 2 AND last_sent_at < '2026-11-11')
                  OR assigned_account_id IS NULL
                  OR assigned_account_id NOT IN (
                      SELECT id FROM accounts
                      WHERE COALESCE(health, 'active') NOT IN ('unauthorized', 'banned', 'frozen')
                  )
              )
            """
        ).fetchall()
    ]
    closed_in_progress = len(legacy_ids)
    if legacy_ids:
        for chunk_start in range(0, len(legacy_ids), 400):
            chunk = legacy_ids[chunk_start : chunk_start + 400]
            ph = ",".join("?" for _ in chunk)
            for rid, raw_extra in conn.execute(
                f"SELECT id, extra_json FROM campaign_recipients WHERE id IN ({ph})",
                chunk,
            ).fetchall():
                new_extra = raw_extra
                if raw_extra and "fine_status" in str(raw_extra):
                    try:
                        parsed = json.loads(raw_extra)
                        if isinstance(parsed, dict) and str(parsed.get("fine_status") or "").startswith("need_step"):
                            parsed["fine_status"] = "completed"
                            new_extra = json.dumps(parsed, ensure_ascii=False)
                    except Exception:
                        pass
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET status = 'completed',
                        error_text = NULL,
                        extra_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (new_extra, now_ts, int(rid)),
                )

    # 2. Scrub CreatorOS -> SoftUGC in recipient step texts, campaign_steps, and campaign names
    rec_rows = conn.execute(
        """
        SELECT id, step1_text, step2_text, step3_text
        FROM campaign_recipients
        WHERE lower(COALESCE(step1_text, '')) LIKE '%creatoros%'
           OR lower(COALESCE(step2_text, '')) LIKE '%creatoros%'
           OR lower(COALESCE(step3_text, '')) LIKE '%creatoros%'
        """
    ).fetchall()
    scrubbed_recipients = 0
    for r in rec_rows:
        rid = int(r[0])
        s1 = creatoros_re.sub("SoftUGC", r[1]) if r[1] else r[1]
        s2 = creatoros_re.sub("SoftUGC", r[2]) if r[2] else r[2]
        s3 = creatoros_re.sub("SoftUGC", r[3]) if r[3] else r[3]
        conn.execute(
            """
            UPDATE campaign_recipients
            SET step1_text = ?, step2_text = ?, step3_text = ?, updated_at = ?
            WHERE id = ?
            """,
            (s1, s2, s3, now_ts, rid),
        )
        scrubbed_recipients += 1

    for srow in conn.execute(
        "SELECT id, template_text FROM campaign_steps WHERE lower(COALESCE(template_text, '')) LIKE '%creatoros%'"
    ).fetchall():
        conn.execute(
            "UPDATE campaign_steps SET template_text = ? WHERE id = ?",
            (creatoros_re.sub("SoftUGC", srow[1]), int(srow[0])),
        )

    for crow in conn.execute(
        "SELECT id, name FROM campaigns WHERE lower(COALESCE(name, '')) LIKE '%creatoros%'"
    ).fetchall():
        clean_cname = re.sub(r"\s*/\s*CreatorOS\b", "", str(crow[1]), flags=re.IGNORECASE)
        clean_cname = creatoros_re.sub("SoftUGC", clean_cname).strip()
        conn.execute(
            "UPDATE campaigns SET name = ?, updated_at = ? WHERE id = ?",
            (clean_cname, now_ts, int(crow[0])),
        )

    # 3. Re-order untouched pending recipients in Все2 campaigns so newest appended leads go first
    reordered_pending = 0
    vse2_camps = [
        int(c_row[0])
        for c_row in conn.execute("SELECT id, name FROM campaigns").fetchall()
        if "все2" in str(c_row[1] or "").casefold()
    ]
    for cid in vse2_camps:
        pending_ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM campaign_recipients WHERE campaign_id = ? AND status = 'pending' ORDER BY id ASC",
                (cid,),
            ).fetchall()
        ]
        if len(pending_ids) >= 2:
            max_id_row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM campaign_recipients").fetchone()
            offset = int(max_id_row[0] or 0) + 100000
            for old_id in pending_ids:
                conn.execute(
                    "UPDATE campaign_recipients SET id = ? WHERE id = ?",
                    (old_id + offset, old_id),
                )
            for src_old_id, dst_new_id in zip(reversed(pending_ids), pending_ids):
                conn.execute(
                    "UPDATE campaign_recipients SET id = ? WHERE id = ?",
                    (dst_new_id, src_old_id + offset),
                )
            reordered_pending += len(pending_ids)

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('freeze_legacy_1300_and_scrub_creatoros_v1', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {
        "closed_in_progress": closed_in_progress,
        "scrubbed_recipients": scrubbed_recipients,
        "reordered_pending": reordered_pending,
    }


def apply_outreach_step1_repair_v2(conn: sqlite3.Connection) -> dict:
    from app.outreach import _clean_step1_text

    now_ts = utc_now()
    closed_yesterday = conn.execute(
        """
        UPDATE campaign_recipients
        SET status = 'completed',
            error_text = NULL,
            updated_at = ?
        WHERE status = 'in_progress'
          AND (last_sent_at IS NULL OR last_sent_at < '2026-11-11')
        """,
        (now_ts,),
    ).rowcount

    repaired = 0
    skipped_broken = 0
    pending_rows = conn.execute(
        """
        SELECT id, company, name, step1_text
        FROM campaign_recipients
        WHERE status = 'pending' AND step1_text IS NOT NULL
        """
    ).fetchall()
    for r in pending_rows:
        rid = int(r[0])
        comp = r[1] or r[2]
        raw_s1 = str(r[3])
        cleaned, err = _clean_step1_text(raw_s1, comp)
        if err is not None or not cleaned:
            conn.execute(
                """
                UPDATE campaign_recipients
                SET status = 'completed',
                    error_text = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (now_ts, rid),
            )
            skipped_broken += 1
        elif cleaned != raw_s1:
            conn.execute(
                """
                UPDATE campaign_recipients
                SET step1_text = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (cleaned, now_ts, rid),
            )
            repaired += 1

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('repair_truncated_step1_and_freeze_yesterday_v2', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {
        "closed_yesterday": closed_yesterday,
        "repaired": repaired,
        "skipped_broken": skipped_broken,
    }


def apply_purge_offline_non_icp_v3(conn: sqlite3.Connection) -> dict:
    from app.outreach import _fix_mojibake, is_offline_non_icp_contact

    now_ts = utc_now()
    rows = conn.execute(
        """
        SELECT id, campaign_id, username, name, company, website, their_angle
        FROM campaign_recipients
        WHERE status = 'pending'
          AND COALESCE(current_step, 0) = 0
          AND last_sent_at IS NULL
        """
    ).fetchall()

    delete_ids: list[int] = []
    fixed_mojibake = 0
    touched_campaigns: set[int] = set()
    for r in rows:
        rid = int(r[0])
        cid = int(r[1])
        uname, name, comp, web, angle = r[2], r[3], r[4], r[5], r[6]
        if is_offline_non_icp_contact(
            username=uname,
            name=name,
            company=comp,
            website=web,
            their_angle=angle,
        ):
            delete_ids.append(rid)
            touched_campaigns.add(cid)
        elif angle and ("Ð" in str(angle) or "Ñ" in str(angle)):
            clean_angle = _fix_mojibake(angle)
            if clean_angle != angle:
                conn.execute(
                    "UPDATE campaign_recipients SET their_angle = ?, note = ?, updated_at = ? WHERE id = ?",
                    (clean_angle, clean_angle, now_ts, rid),
                )
                fixed_mojibake += 1

    if delete_ids:
        for start in range(0, len(delete_ids), 400):
            chunk = delete_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            conn.execute(f"DELETE FROM campaign_recipients WHERE id IN ({ph})", chunk)

    for cid in touched_campaigns:
        crow = conn.execute("SELECT name FROM campaigns WHERE id = ?", (cid,)).fetchone()
        if crow and "База Все2 (" in str(crow[0]):
            total_now = conn.execute(
                "SELECT COUNT(*) FROM campaign_recipients WHERE campaign_id = ?", (cid,)
            ).fetchone()[0]
            formatted_total = f"{int(total_now):,}".replace(",", " ")
            import re as _re

            new_name = _re.sub(r"\(\d[\d\s]*\s*лида?\)", f"({formatted_total} лидов)", str(crow[0]))
            conn.execute(
                "UPDATE campaigns SET name = ?, updated_at = ? WHERE id = ?",
                (new_name, now_ts, cid),
            )

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('purge_offline_non_icp_contacts_v3', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {"deleted": len(delete_ids), "fixed_mojibake": fixed_mojibake}


def apply_canonical_vlad_outreach_v4(conn: sqlite3.Connection) -> dict:
    import re as _re
    from app.outreach import _fix_mojibake, is_offline_non_icp_contact
    from leadgen.outreach_copy import (
        VLAD_STEP2_TEMPLATE,
        VLAD_STEP3_TEXT,
        clean_brand_name,
        upgrade_to_vlad_step1,
    )

    now_ts = utc_now()
    all_camps = conn.execute("SELECT id, name FROM campaigns").fetchall()
    b2b_camps = [
        r for r in all_camps
        if not any(k in str(r[1] or "").lower() for k in ("ваканс", "vacanc", "job"))
    ]
    b2b_cids = [int(r[0]) for r in b2b_camps]
    camp_names = {int(r[0]): str(r[1] or "") for r in b2b_camps}

    updated_steps_campaigns = 0
    for cid in b2b_cids:
        cname_low = camp_names[cid].lower()
        is_wa = "(wa)" in cname_low or "whatsapp" in cname_low
        steps = conn.execute(
            "SELECT step_order, delay_hours, template_text, image_url FROM campaign_steps WHERE campaign_id = ? ORDER BY step_order ASC",
            (cid,),
        ).fetchall()
        if not steps:
            continue
        s1_tpl = str(steps[0][2] or "{step1_text}").replace("\u2028", "\n").strip() or "{step1_text}"
        needs_step_upgrade = (
            len(steps) == 3
            and (
                any("\u2028" in str(s[2] or "") for s in steps)
                or any("{followup_" in str(s[2] or "") for s in steps)
                or int(steps[2][1] or 0) == 72
                or str(steps[1][2] or "").strip() != VLAD_STEP2_TEMPLATE
                or str(steps[2][2] or "").strip() != VLAD_STEP3_TEXT
                or (not is_wa and not str(steps[2][3] or "").strip())
                or (is_wa and bool(str(steps[2][3] or "").strip()))
            )
        )
        if needs_step_upgrade:
            step3_img = None if is_wa else CANONICAL_STEP3_IMAGE_URL
            conn.execute("DELETE FROM campaign_steps WHERE campaign_id = ?", (cid,))
            conn.executemany(
                """
                INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, image_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (cid, 1, 0, s1_tpl if s1_tpl in ("{step1_text}", "{first_touch}") else "{step1_text}", None, now_ts),
                    (cid, 2, 24, VLAD_STEP2_TEMPLATE, None, now_ts),
                    (cid, 3, 24, VLAD_STEP3_TEXT, step3_img, now_ts),
                ],
            )
            updated_steps_campaigns += 1

    healed_spambot = 0
    deleted_ids: list[int] = []
    upgraded_drafts = 0
    touched_campaigns: set[int] = set()

    if b2b_cids:
        ph_cids = ",".join("?" for _ in b2b_cids)
        # Heal untouched step=0 recipients that failed due to @SpamBot WITHOUT unpausing paused campaigns
        healed_spambot = int(
            conn.execute(
                f"""
                UPDATE campaign_recipients
                SET status = 'pending', error_text = NULL, updated_at = ?
                WHERE campaign_id IN ({ph_cids})
                  AND status = 'failed'
                  AND COALESCE(current_step, 0) = 0
                  AND last_sent_at IS NULL
                  AND (
                      error_text LIKE '%SpamBot%'
                      OR error_text LIKE '%cannot message non-contacts%'
                      OR error_text LIKE '%spam-reported%'
                      OR error_text LIKE '%PeerFlood%'
                  )
                """,
                (now_ts, *b2b_cids),
            ).rowcount
            or 0
        )

        rows = conn.execute(
            f"""
            SELECT id, campaign_id, telegram_user_id, username, phone, name, company,
                   website, category, their_angle, note, step1_text
            FROM campaign_recipients
            WHERE campaign_id IN ({ph_cids})
              AND status = 'pending'
              AND COALESCE(current_step, 0) = 0
              AND last_sent_at IS NULL
            """,
            tuple(b2b_cids),
        ).fetchall()

        for r in rows:
            rid = int(r[0])
            cid = int(r[1])
            tg_id = r[2]
            uname = str(r[3] or "").strip().lstrip("@")
            phone = str(r[4] or "").strip()
            name = str(r[5] or "").strip()
            comp = str(r[6] or "").strip()
            site = str(r[7] or "").strip()
            cat = str(r[8] or "").strip()
            angle = _fix_mojibake(r[9] or r[10] or "")
            raw_s1 = str(r[11] or "")

            has_handle = bool(
                uname or phone or (tg_id is not None and not (900000 <= int(tg_id) <= 999999))
            )
            if not has_handle or is_offline_non_icp_contact(
                username=uname,
                name=name,
                company=comp,
                website=site,
                their_angle=f"{angle} {raw_s1}",
            ):
                deleted_ids.append(rid)
                touched_campaigns.add(cid)
                continue

            new_s1 = upgrade_to_vlad_step1(
                raw_s1,
                company=comp,
                name=name,
                site=site,
                category=cat,
                their_angle=angle,
            )
            new_comp = clean_brand_name(comp, site=site, their_angle=angle, lead_name=name) or None
            conn.execute(
                """
                UPDATE campaign_recipients
                SET company = ?,
                    their_angle = ?,
                    step1_text = ?,
                    step2_text = NULL,
                    step3_text = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_comp, angle or None, new_s1, now_ts, rid),
            )
            upgraded_drafts += 1

    if deleted_ids:
        for start in range(0, len(deleted_ids), 400):
            chunk = deleted_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            conn.execute(f"DELETE FROM campaign_recipients WHERE id IN ({ph})", chunk)

    for cid in touched_campaigns:
        crow = conn.execute("SELECT name FROM campaigns WHERE id = ?", (cid,)).fetchone()
        if crow and "База Все2 (" in str(crow[0]):
            total_now = conn.execute(
                "SELECT COUNT(*) FROM campaign_recipients WHERE campaign_id = ?", (cid,)
            ).fetchone()[0]
            formatted_total = f"{int(total_now):,}".replace(",", " ")
            new_name = _re.sub(r"\(\d[\d\s]*\s*лида?\)", f"({formatted_total} лидов)", str(crow[0]))
            conn.execute(
                "UPDATE campaigns SET name = ?, updated_at = ? WHERE id = ?",
                (new_name, now_ts, cid),
            )

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('canonical_vlad_outreach_v4', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {
        "updated_steps_campaigns": updated_steps_campaigns,
        "healed_spambot": healed_spambot,
        "deleted_non_icp_or_phantom": len(deleted_ids),
        "upgraded_drafts": upgraded_drafts,
    }


def apply_canonical_vlad_outreach_v5(conn: sqlite3.Connection, *, force: bool = False) -> dict:
    import json as _json
    import re as _re
    from app.outreach import _clean_handle, _fix_mojibake, is_offline_non_icp_contact
    from leadgen.outreach_copy import REVSHARE_OFFER_TEXT, upgrade_to_vlad_step1

    if not force:
        already = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'canonical_vlad_outreach_v5'"
        ).fetchone()
        if already is not None:
            return {
                "already_applied": True,
                "closed_in_progress": 0,
                "backfilled_sent_account": 0,
                "moved_to_vse2": 0,
                "dedup_deleted_from_auto": 0,
            }

    now_ts = utc_now()
    all_camps = conn.execute("SELECT id, name FROM campaigns ORDER BY id ASC").fetchall()
    b2b_cids = [
        int(r[0])
        for r in all_camps
        if not any(k in str(r[1] or "").lower() for k in ("ваканс", "vacanc"))
    ]

    # (a) Close all old in_progress recipients with current_step >= 1 in B2B campaigns
    closed_in_progress = 0
    if b2b_cids:
        ph_cids = ",".join("?" for _ in b2b_cids)
        old_inprog_rows = conn.execute(
            f"""
            SELECT id, extra_json
            FROM campaign_recipients
            WHERE campaign_id IN ({ph_cids})
              AND COALESCE(current_step, 0) >= 1
              AND status = 'in_progress'
            """,
            tuple(b2b_cids),
        ).fetchall()
        for r in old_inprog_rows:
            rid = int(r[0])
            raw_extra = r[1]
            new_extra = raw_extra
            if raw_extra and "fine_status" in str(raw_extra):
                try:
                    parsed = _json.loads(raw_extra)
                    if isinstance(parsed, dict) and str(parsed.get("fine_status") or "").startswith("need_step"):
                        parsed["fine_status"] = "completed"
                        new_extra = _json.dumps(parsed, ensure_ascii=False)
                except Exception:
                    pass
            conn.execute(
                """
                UPDATE campaign_recipients
                SET status = 'completed',
                    extra_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_extra, now_ts, rid),
            )
            closed_in_progress += 1

    # (b) Backfill sent_account_id on historical campaign_recipients (current_step >= 1) via dialogs + messages(direction='out')
    backfilled_sent_account = 0
    hist_rows = conn.execute(
        """
        SELECT id, telegram_user_id, username, phone, lead_id
        FROM campaign_recipients
        WHERE COALESCE(current_step, 0) >= 1
          AND sent_account_id IS NULL
        """
    ).fetchall()
    for r in hist_rows:
        rid = int(r[0])
        raw_tg_id = r[1]
        real_peer_id: int | None = None
        if raw_tg_id is not None:
            try:
                cand_pid = int(raw_tg_id)
                if not (900000 <= cand_pid <= 999999):
                    real_peer_id = cand_pid
            except (TypeError, ValueError):
                real_peer_id = None
        clean_u = (_clean_handle(r[2]) or "").lower()
        clean_ph = str(r[3] or "").strip()
        lead_id_val = int(r[4]) if r[4] is not None else None
        peer_str = str(real_peer_id) if real_peer_id is not None else ""

        if not (clean_u or peer_str or clean_ph or lead_id_val is not None):
            continue

        found_acc = conn.execute(
            """
            SELECT d.account_id
            FROM dialogs d
            JOIN messages m ON m.dialog_id = d.id
            WHERE m.direction = 'out'
              AND (
                  (? != '' AND lower(trim(coalesce(d.username, ''), '@')) = lower(?))
                  OR (? != '' AND d.peer_id = ?)
                  OR (? != '' AND coalesce(d.phone, '') = ?)
                  OR (? IS NOT NULL AND d.lead_id = ?)
              )
            ORDER BY m.sent_at DESC, m.id DESC
            LIMIT 1
            """,
            (
                clean_u,
                clean_u,
                peer_str,
                real_peer_id,
                clean_ph,
                clean_ph,
                lead_id_val,
                lead_id_val,
            ),
        ).fetchone()
        if found_acc is not None and found_acc[0] is not None:
            acc_id_val = int(found_acc[0])
            conn.execute(
                """
                UPDATE campaign_recipients
                SET sent_account_id = ?,
                    assigned_account_id = COALESCE(assigned_account_id, ?),
                    updated_at = ?
                WHERE id = ?
                """,
                (acc_id_val, acc_id_val, now_ts, rid),
            )
            backfilled_sent_account += 1

    # (c) Consolidate untouched clean TG leads (step=0, pending) from Leadgen Auto (TG) into SoftUGC — База Все2%
    moved_to_vse2 = 0
    dedup_deleted_from_auto = 0
    vse2_cid: int | None = None
    auto_tg_cid: int | None = None
    for r in all_camps:
        cid = int(r[0])
        cname = str(r[1] or "").strip()
        cname_low = cname.lower()
        if (
            vse2_cid is None
            and cname_low.startswith("softugc — база все2")
            and "(wa)" not in cname_low
            and "whatsapp" not in cname_low
        ):
            vse2_cid = cid
        elif auto_tg_cid is None and cname_low == "leadgen auto (tg)":
            auto_tg_cid = cid

    if vse2_cid is not None and auto_tg_cid is not None and vse2_cid != auto_tg_cid:
        existing_vse2_unames = {
            (_clean_handle(r[0]) or "").lower()
            for r in conn.execute(
                "SELECT username FROM campaign_recipients WHERE campaign_id = ?",
                (vse2_cid,),
            ).fetchall()
            if _clean_handle(r[0])
        }
        auto_pending_rows = conn.execute(
            """
            SELECT id, username, name, company, website, category, their_angle, note, step1_text
            FROM campaign_recipients
            WHERE campaign_id = ?
              AND COALESCE(current_step, 0) = 0
              AND status = 'pending'
            ORDER BY id ASC
            """,
            (auto_tg_cid,),
        ).fetchall()
        for r in auto_pending_rows:
            rid = int(r[0])
            clean_u = _clean_handle(r[1])
            if not clean_u or not _re.fullmatch(r"[A-Za-z0-9_]{3,32}", clean_u):
                continue
            name_val = str(r[2] or "").strip()
            comp_val = str(r[3] or "").strip()
            site_val = str(r[4] or "").strip()
            cat_val = str(r[5] or "").strip()
            angle_val = _fix_mojibake(r[6] or r[7] or "")
            raw_s1 = str(r[8] or "").strip()
            if is_offline_non_icp_contact(
                username=clean_u,
                name=name_val,
                company=comp_val,
                website=site_val,
                their_angle=f"{angle_val} {raw_s1}",
            ):
                continue
            uname_key = clean_u.lower()
            if uname_key in existing_vse2_unames:
                conn.execute("DELETE FROM campaign_recipients WHERE id = ?", (rid,))
                dedup_deleted_from_auto += 1
            else:
                new_s1 = raw_s1
                if not new_s1 or "SoftUGC" not in new_s1 or REVSHARE_OFFER_TEXT not in new_s1:
                    new_s1 = upgrade_to_vlad_step1(
                        raw_s1,
                        company=comp_val,
                        name=name_val,
                        site=site_val,
                        category=cat_val,
                        their_angle=angle_val,
                    )
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET campaign_id = ?,
                        username = ?,
                        step1_text = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (vse2_cid, clean_u, new_s1, now_ts, rid),
                )
                existing_vse2_unames.add(uname_key)
                moved_to_vse2 += 1

        conn.execute(
            """
            UPDATE campaigns
            SET status = 'paused',
                leadgen_enabled = 0,
                updated_at = ?
            WHERE id IN (?, ?)
            """,
            (now_ts, vse2_cid, auto_tg_cid),
        )
        crow_vse2 = conn.execute("SELECT name FROM campaigns WHERE id = ?", (vse2_cid,)).fetchone()
        if crow_vse2 and "База Все2 (" in str(crow_vse2[0]):
            total_now = conn.execute(
                "SELECT COUNT(*) FROM campaign_recipients WHERE campaign_id = ?",
                (vse2_cid,),
            ).fetchone()[0]
            formatted_total = f"{int(total_now):,}".replace(",", " ")
            new_name = _re.sub(
                r"\(\d[\d\s]*\s*лида?(?:ов)?\)|\(\d[\d\s]*\s*лидов\)",
                f"({formatted_total} лидов)",
                str(crow_vse2[0]),
            )
            conn.execute(
                "UPDATE campaigns SET name = ?, updated_at = ? WHERE id = ?",
                (new_name, now_ts, vse2_cid),
            )

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('canonical_vlad_outreach_v5', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {
        "already_applied": False,
        "closed_in_progress": closed_in_progress,
        "backfilled_sent_account": backfilled_sent_account,
        "moved_to_vse2": moved_to_vse2,
        "dedup_deleted_from_auto": dedup_deleted_from_auto,
    }


def apply_disable_vacancy_outreach_v6(
    conn: sqlite3.Connection, *, force: bool = False
) -> dict:
    import json
    import re as _re

    if not force:
        done = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'disable_vacancy_outreach_v6'"
        ).fetchone()
        if done is not None:
            return {"already_applied": True}

    now_ts = utc_now()
    vac_name_re = _re.compile(
        r"(?:ваканс|vacanc|отклик\w*\s+на\s+ваканс|tg[\s_-]*jobs?\b)",
        _re.IGNORECASE,
    )
    qa_name_re = _re.compile(r"(?:\[qa|qa\s+тест|тест\s+своих)", _re.IGNORECASE)

    vac_cids: list[int] = []
    for crow in conn.execute("SELECT id, name, leadgen_sources_json FROM campaigns").fetchall():
        cname = str(crow["name"] or "")
        lg_json = str(crow["leadgen_sources_json"] or "").lower()
        is_vac = bool(vac_name_re.search(cname)) or ('"vacancies' in lg_json)
        if is_vac and not qa_name_re.search(cname):
            vac_cids.append(int(crow["id"]))

    closed_pending = 0
    closed_in_progress = 0
    closed_failed = 0
    if vac_cids:
        placeholders = ",".join("?" for _ in vac_cids)
        cur_p = conn.execute(
            f"""
            UPDATE campaign_recipients
            SET status = 'completed',
                error_text = 'Остановлено: рассылка по вакансиям отключена (устаревшая очередь)',
                updated_at = ?
            WHERE campaign_id IN ({placeholders})
              AND status = 'pending'
            """,
            (now_ts, *vac_cids),
        )
        closed_pending = int(cur_p.rowcount or 0)

        cur_ip = conn.execute(
            f"""
            UPDATE campaign_recipients
            SET status = 'completed',
                error_text = 'Остановлено: фоллоу-апы по вакансиям отменены',
                updated_at = ?
            WHERE campaign_id IN ({placeholders})
              AND status = 'in_progress'
            """,
            (now_ts, *vac_cids),
        )
        closed_in_progress = int(cur_ip.rowcount or 0)

        cur_f = conn.execute(
            f"""
            UPDATE campaign_recipients
            SET status = 'completed',
                error_text = COALESCE(error_text, 'Остановлено: рассылка по вакансиям отключена'),
                updated_at = ?
            WHERE campaign_id IN ({placeholders})
              AND status = 'failed'
            """,
            (now_ts, *vac_cids),
        )
        closed_failed = int(cur_f.rowcount or 0)

        conn.execute(
            f"""
            UPDATE campaigns
            SET status = CASE WHEN status IN ('running', 'completed') THEN 'paused' ELSE status END,
                account_id = NULL,
                account_ids_json = '[]',
                leadgen_enabled = 0,
                leadgen_daily_quota = 0,
                leadgen_sources_json = '[]',
                updated_at = ?
            WHERE id IN ({placeholders})
            """,
            (now_ts, *vac_cids),
        )

    kv_row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = 'leadgen_config'"
    ).fetchone()
    if kv_row and kv_row["value"]:
        try:
            parsed_cfg = json.loads(kv_row["value"])
            if isinstance(parsed_cfg, dict):
                vac_sec = dict(parsed_cfg.get("vacancies") or {})
                vac_sec["enabled"] = False
                vac_sec["daily_limit"] = 0
                parsed_cfg["vacancies"] = vac_sec
                conn.execute(
                    """
                    UPDATE kv_settings
                    SET value = ?, updated_at = ?
                    WHERE key = 'leadgen_config'
                    """,
                    (json.dumps(parsed_cfg, ensure_ascii=False, indent=2), now_ts),
                )
        except Exception:
            pass

    try:
        cfg_path = Path(
            os.environ.get("LEADGEN_CONFIG_PATH") or (ROOT / "data" / "leadgen_config.json")
        )
        if cfg_path.is_file():
            disk_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(disk_cfg, dict):
                vac_disk = dict(disk_cfg.get("vacancies") or {})
                vac_disk["enabled"] = False
                vac_disk["daily_limit"] = 0
                disk_cfg["vacancies"] = vac_disk
                cfg_path.write_text(
                    json.dumps(disk_cfg, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
    except Exception:
        pass

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('disable_vacancy_outreach_v6', '1', ?)",
        (now_ts,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('cloud_persistence_dirty_at', ?, ?)",
        (now_ts, now_ts),
    )
    conn.commit()
    return {
        "already_applied": False,
        "paused_vacancy_campaigns": len(vac_cids),
        "closed_pending": closed_pending,
        "closed_in_progress": closed_in_progress,
        "closed_failed": closed_failed,
    }


def apply_sniper_icp_cleanup_v7(
    conn: sqlite3.Connection, *, force: bool = False
) -> dict:
    if not force:
        done = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'sniper_icp_cleanup_v7'"
        ).fetchone()
        if done is not None:
            return {"already_applied": True}

    from app.hygiene import heal_crm_hygiene

    heal_res = heal_crm_hygiene(conn, clear_stale_stage_errors=True)
    # Upgrade persisted leadgen_config (if present) to Sniper ICP defaults:
    # disable noisy agency/freelance TG chats & external GitHub/HN limit while keeping buyer/ad sources on.
    try:
        cfg_row = conn.execute(
            "SELECT value FROM kv_settings WHERE key = 'leadgen_config'"
        ).fetchone()
        if cfg_row and cfg_row["value"]:
            import json as _json
            from app.leadgen_settings import _normalize_config, _resolve_config_json_path
            from app.runtime_config import is_vps_runtime

            existing_cfg = _json.loads(str(cfg_row["value"]))
            if isinstance(existing_cfg, dict):
                b2b = existing_cfg.setdefault("b2b", {})
                sources = b2b.setdefault("sources", {})
                sources["tg_groups"] = False
                for buyer_src in ("meta_ads", "social_x_reddit", "tg_ad_spy", "channel_graph", "buyer_catalogs", "yc_ph"):
                    sources.setdefault(buyer_src, True)
                noisy_chats = {"shopifyeasy", "solofounders", "solofounderschat"}
                for g_key in ("tg_groups_old", "tg_groups_new"):
                    if isinstance(b2b.get(g_key), list):
                        b2b[g_key] = [
                            g for g in b2b[g_key] if str(g or "").strip().lstrip("@").lower() not in noisy_chats
                        ]
                limits = b2b.setdefault("limits", {})
                limits["external_limit"] = 0
                norm_cfg = _normalize_config(existing_cfg)
                serialized_cfg = _json.dumps(norm_cfg, ensure_ascii=False, indent=2)
                conn.execute(
                    "UPDATE kv_settings SET value = ?, updated_at = ? WHERE key = 'leadgen_config'",
                    (serialized_cfg, utc_now()),
                )
                if is_vps_runtime() or os.environ.get("LEADGEN_CONFIG_PATH", "").strip():
                    cfg_p = _resolve_config_json_path()
                    cfg_p.parent.mkdir(parents=True, exist_ok=True)
                    cfg_p.write_text(serialized_cfg, encoding="utf-8")
    except Exception:
        pass
    now_ts = utc_now()
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('sniper_icp_cleanup_v7', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {
        "already_applied": False,
        **heal_res,
    }


def apply_ofm_and_top_veins_v8(
    conn: sqlite3.Connection, *, force: bool = False
) -> dict:
    """Idempotently enable OFM review queue, FB/TG buyer groups, and top-3 high-yield veins."""
    if not force:
        done = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'ofm_and_top_veins_v8'"
        ).fetchone()
        if done is not None:
            return {"already_applied": True}

    try:
        cfg_row = conn.execute(
            "SELECT value FROM kv_settings WHERE key = 'leadgen_config'"
        ).fetchone()
        if cfg_row and cfg_row["value"]:
            import json as _json
            from app.leadgen_settings import DEFAULT_LEADGEN_CONFIG, _normalize_config, _resolve_config_json_path
            from app.runtime_config import is_vps_runtime

            existing_cfg = _json.loads(str(cfg_row["value"]))
            if isinstance(existing_cfg, dict):
                b2b = existing_cfg.setdefault("b2b", {})
                sources = b2b.setdefault("sources", {})
                for src_k in (
                    "tg_groups",
                    "ofm_groups",
                    "facebook_groups",
                    "app_stores",
                    "ats_hiring",
                    "ph_detailed",
                ):
                    sources[src_k] = True
                if not b2b.get("ofm_tg_groups"):
                    b2b["ofm_tg_groups"] = list(DEFAULT_LEADGEN_CONFIG["b2b"]["ofm_tg_groups"])
                existing_new = [str(x).strip().lstrip("@") for x in (b2b.get("tg_groups_new") or []) if str(x).strip()]
                for chat in DEFAULT_LEADGEN_CONFIG["b2b"]["tg_groups_new"]:
                    if chat not in existing_new:
                        existing_new.append(chat)
                b2b["tg_groups_new"] = existing_new
                norm_cfg = _normalize_config(existing_cfg)
                serialized_cfg = _json.dumps(norm_cfg, ensure_ascii=False, indent=2)
                conn.execute(
                    "UPDATE kv_settings SET value = ?, updated_at = ? WHERE key = 'leadgen_config'",
                    (serialized_cfg, utc_now()),
                )
                if is_vps_runtime() or os.environ.get("LEADGEN_CONFIG_PATH", "").strip():
                    cfg_p = _resolve_config_json_path()
                    cfg_p.parent.mkdir(parents=True, exist_ok=True)
                    cfg_p.write_text(serialized_cfg, encoding="utf-8")
    except Exception:
        pass

    now_ts = utc_now()
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('ofm_and_top_veins_v8', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {"already_applied": False}


def apply_whatsapp_d2c_and_fb_groups_v9(
    conn: sqlite3.Connection, *, force: bool = False
) -> dict:
    """Idempotently enable d2c_whatsapp and default public Facebook groups in config."""
    if not force:
        done = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'whatsapp_d2c_and_fb_groups_v9'"
        ).fetchone()
        if done is not None:
            return {"already_applied": True}

    import json as _json
    from app.leadgen_settings import DEFAULT_LEADGEN_CONFIG, _normalize_config, _resolve_config_json_path
    from app.runtime_config import is_vps_runtime

    cfg_row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = 'leadgen_config'"
    ).fetchone()
    cfg_p = _resolve_config_json_path()
    existing_cfg = None
    if cfg_row and cfg_row["value"]:
        existing_cfg = _json.loads(str(cfg_row["value"]))
    elif cfg_p.is_file():
        existing_cfg = _json.loads(cfg_p.read_text(encoding="utf-8"))

    if isinstance(existing_cfg, dict):
        b2b = existing_cfg.setdefault("b2b", {})
        sources = b2b.setdefault("sources", {})
        sources["d2c_whatsapp"] = True
        sources["facebook_groups"] = True
        if not b2b.get("fb_group_urls"):
            b2b["fb_group_urls"] = list(DEFAULT_LEADGEN_CONFIG["b2b"]["fb_group_urls"])
        norm_cfg = _normalize_config(existing_cfg)
        serialized_cfg = _json.dumps(norm_cfg, ensure_ascii=False, indent=2)
        now_cfg_ts = utc_now()
        if cfg_row:
            conn.execute(
                "UPDATE kv_settings SET value = ?, updated_at = ? WHERE key = 'leadgen_config'",
                (serialized_cfg, now_cfg_ts),
            )
        if cfg_p.is_file() or is_vps_runtime() or os.environ.get("LEADGEN_CONFIG_PATH", "").strip():
            cfg_p.parent.mkdir(parents=True, exist_ok=True)
            cfg_p.write_text(serialized_cfg, encoding="utf-8")

    now_ts = utc_now()
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('whatsapp_d2c_and_fb_groups_v9', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {"already_applied": False}


def apply_zero_fake_wa_antiban_v10(
    conn: sqlite3.Connection, *, force: bool = False
) -> dict:
    """Idempotently enforce WA anti-ban limit=6 and clean scraped D2C email/name HTML artifacts."""
    if not force:
        done = conn.execute(
            "SELECT 1 FROM kv_settings WHERE key = 'zero_fake_wa_antiban_v10'"
        ).fetchone()
        if done is not None:
            return {"already_applied": True}

    import re as _re

    now_ts = utc_now()
    wa_camp_updated = conn.execute(
        """
        UPDATE campaigns
        SET daily_limit = 6,
            leadgen_daily_quota = CASE WHEN COALESCE(leadgen_daily_quota, 0) > 6 THEN 6 ELSE leadgen_daily_quota END,
            updated_at = ?
        WHERE lower(trim(name)) = 'leadgen auto (wa)'
          AND daily_limit > 6
        """,
        (now_ts,),
    ).rowcount

    emails_fixed = 0
    for row in conn.execute(
        "SELECT id, email FROM leads WHERE email IS NOT NULL AND trim(email) != ''"
    ).fetchall():
        raw_em = str(row["email"] or "").strip()
        clean_em = _re.sub(r"^(?:\\?u003[ec]|u003[ec]|[<>])+", "", raw_em, flags=_re.I).strip()
        if clean_em != raw_em:
            conn.execute(
                "UPDATE leads SET email = ?, updated_at = ? WHERE id = ?",
                (clean_em, now_ts, int(row["id"])),
            )
            emails_fixed += 1

    names_fixed = 0
    generic_title_re = _re.compile(
        r"^(?:contact(?:\s+(?:us|information))?|تواصل\s+معنا|about\s+us|get\s+in\s+touch)$",
        _re.I,
    )
    for row in conn.execute(
        """
        SELECT id, name, company FROM leads
        WHERE lower(COALESCE(lead_source, '')) = 'd2c_whatsapp'
          AND company IS NOT NULL AND trim(company) != ''
        """
    ).fetchall():
        nm = str(row["name"] or "").strip()
        comp = str(row["company"] or "").strip()
        if not nm or generic_title_re.match(nm) or (nm.lower().startswith("contact ") and len(nm) > len(comp)):
            conn.execute(
                "UPDATE leads SET name = ?, updated_at = ? WHERE id = ?",
                (comp, now_ts, int(row["id"])),
            )
            names_fixed += 1

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('zero_fake_wa_antiban_v10', '1', ?)",
        (now_ts,),
    )
    conn.commit()
    return {
        "already_applied": False,
        "wa_campaigns_updated": int(wa_camp_updated or 0),
        "emails_fixed": emails_fixed,
        "names_fixed": names_fixed,
    }


def apply_inbox_strict_clients_hygiene_v11(
    conn: sqlite3.Connection, *, force: bool = False
) -> dict:
    """Detach ineligible bot/service dialogs and quarantine uncontacted or pre-SoftUGC personal DMs."""
    with locked_conn(conn):
        if not force:
            done = conn.execute(
                "SELECT 1 FROM kv_settings WHERE key = 'inbox_strict_clients_hygiene_v11'"
            ).fetchone()
            if done is not None:
                return {"already_applied": True}

        from app.digest import heal_reply_notifications

        healed_alerts = heal_reply_notifications(conn)
        now_ts = utc_now()

        uncontacted_quarantined = conn.execute(
            """
            UPDATE campaign_recipients
            SET status = 'failed',
                error_text = 'uncontacted_personal_chat_hygiene_v11',
                updated_at = ?
            WHERE lead_id IS NULL
              AND status = 'replied'
              AND (
                  COALESCE(current_step, 0) = 0
                  OR last_sent_at IS NULL
                  OR trim(last_sent_at) = ''
              )
            """,
            (now_ts,),
        ).rowcount

        pre_softugc_quarantined = conn.execute(
            """
            UPDATE campaign_recipients
            SET status = 'failed',
                error_text = 'pre_softugc_personal_dm_hygiene_v11',
                updated_at = ?
            WHERE lead_id IS NULL
              AND status = 'replied'
              AND last_sent_at IS NOT NULL
              AND last_sent_at < '2026-09-01'
            """,
            (now_ts,),
        ).rowcount

        conn.execute(
            "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('inbox_strict_clients_hygiene_v11', '1', ?)",
            (now_ts,),
        )
        conn.commit()
    return {
        "already_applied": False,
        "healed_alerts": healed_alerts,
        "uncontacted_quarantined": int(uncontacted_quarantined or 0),
        "pre_softugc_quarantined": int(pre_softugc_quarantined or 0),
    }


def _ensure_default_pipeline_stages(conn: sqlite3.Connection) -> None:
    ephemeral = is_ephemeral_runtime()
    stages = DEFAULT_PIPELINE_STAGES if ephemeral else AIRTABLE_PIPELINE_STAGES
    for key, label, position, color in stages:
        conn.execute(
            """
            INSERT OR IGNORE INTO pipeline_stages (key, label, position, color)
            VALUES (?, ?, ?, ?)
            """,
            (key, label, position, color),
        )
    if not ephemeral:
        ensure_airtable_pipeline_stages(conn)


def ensure_airtable_pipeline_stages(conn: sqlite3.Connection) -> list[dict]:
    existing_rows = conn.execute(
        "SELECT key, position FROM pipeline_stages"
    ).fetchall()
    existing_by_key = {str(r[0]): int(r[1]) for r in existing_rows}
    existing_positions = list(existing_by_key.values())
    has_existing_collision = len(existing_positions) != len(set(existing_positions))

    for key, label, position, color in AIRTABLE_PIPELINE_STAGES:
        if key not in existing_by_key:
            insert_pos = position
            if insert_pos in existing_by_key.values():
                insert_pos = (max(existing_by_key.values()) + 1) if existing_by_key else position
            conn.execute(
                """
                INSERT OR IGNORE INTO pipeline_stages (key, label, position, color)
                VALUES (?, ?, ?, ?)
                """,
                (key, label, insert_pos, color),
            )
            existing_by_key[key] = insert_pos
        elif has_existing_collision:
            conn.execute(
                "UPDATE pipeline_stages SET position = ? WHERE key = ?",
                (position, key),
            )
    conn.commit()
    return list_pipeline_stages(conn)


def as_dict(row):
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def valid_statuses(conn: sqlite3.Connection | None = None) -> set[str]:
    allowed = set(STATUSES) | set(AIRTABLE_STAGE_KEYS) | set(KEY_TO_AIRTABLE_STATUS.values())
    if conn is not None:
        try:
            rows = conn.execute("SELECT key FROM pipeline_stages").fetchall()
            allowed.update(str(r[0]) for r in rows if r[0])
        except Exception:
            pass
    return allowed


def normalize_status(raw: str | None, conn: sqlite3.Connection | None = None) -> str:
    if raw is None:
        return "new"
    s = str(raw).strip()
    if not s:
        return "new"
    lower = s.lower()
    if lower in AIRTABLE_STATUS_TO_KEY:
        return AIRTABLE_STATUS_TO_KEY[lower]
    if s in valid_statuses(conn):
        return s
    return s


def status_to_airtable(status: str | None) -> str:
    norm = normalize_status(status)
    return KEY_TO_AIRTABLE_STATUS.get(norm, "New")


def list_pipeline_stages(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT key, label, position, color FROM pipeline_stages ORDER BY position ASC, rowid ASC"
    ).fetchall()
    return [as_dict(row) for row in rows]


def update_pipeline_stage(
    conn: sqlite3.Connection,
    key: str,
    *,
    label: str | None = None,
    position: int | None = None,
    color: str | None = None,
) -> dict:
    clean_key = str(key or "").strip()
    if not clean_key:
        raise LookupError("stage")
    existing = conn.execute(
        "SELECT key, label, position, color FROM pipeline_stages WHERE key = ?",
        (clean_key,),
    ).fetchone()
    if existing is None:
        raise LookupError("stage")
    updates = {}
    if label is not None:
        clean_label = str(label).strip()
        if not clean_label:
            raise ValueError("Укажите название стадии")
        updates["label"] = clean_label
    if position is not None:
        try:
            updates["position"] = int(position)
        except (TypeError, ValueError):
            raise ValueError("Некорректная позиция стадии") from None
    if color is not None:
        updates["color"] = str(color).strip() or None
    if updates:
        assignments = ", ".join(f"{col} = ?" for col in updates)
        conn.execute(
            f"UPDATE pipeline_stages SET {assignments} WHERE key = ?",
            [*updates.values(), clean_key],
        )
        conn.commit()
    row = conn.execute(
        "SELECT key, label, position, color FROM pipeline_stages WHERE key = ?",
        (clean_key,),
    ).fetchone()
    return as_dict(row)


def create_pipeline_stage(
    conn: sqlite3.Connection,
    *,
    key: str | None = None,
    label: str = "",
    position: int | None = None,
    color: str | None = None,
) -> dict:
    clean_label = str(label or "").strip()
    if not clean_label:
        raise ValueError("Укажите название стадии")
    explicit_key = key is not None and str(key).strip() != ""
    if explicit_key:
        clean_key = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(key).strip().lower()).strip("_")
        if not clean_key:
            raise ValueError("Некорректный ключ стадии")
        dup = conn.execute(
            "SELECT 1 FROM pipeline_stages WHERE key = ?", (clean_key,)
        ).fetchone()
        if dup is not None:
            raise ValueError("Стадия с таким ключом уже существует")
    else:
        slug = re.sub(r"[^a-z0-9]+", "_", clean_label.lower()).strip("_")
        base_key = slug or "stage"
        clean_key = base_key
        idx = 1
        while (
            conn.execute(
                "SELECT 1 FROM pipeline_stages WHERE key = ?", (clean_key,)
            ).fetchone()
            is not None
        ):
            idx += 1
            clean_key = f"{base_key}_{idx}"
    if position is None:
        max_pos = conn.execute(
            "SELECT COALESCE(MAX(position), 0) FROM pipeline_stages"
        ).fetchone()[0]
        clean_pos = int(max_pos) + 1
    else:
        try:
            clean_pos = int(position)
        except (TypeError, ValueError):
            raise ValueError("Некорректная позиция стадии") from None
    clean_color = (str(color).strip() if color is not None else "") or "#6366f1"
    conn.execute(
        "INSERT INTO pipeline_stages (key, label, position, color) VALUES (?, ?, ?, ?)",
        (clean_key, clean_label, clean_pos, clean_color),
    )
    conn.commit()
    row = conn.execute(
        "SELECT key, label, position, color FROM pipeline_stages WHERE key = ?",
        (clean_key,),
    ).fetchone()
    return as_dict(row)


def bootstrap_prod_snapshot(conn: sqlite3.Connection) -> bool:
    import json

    snap_path = Path(__file__).resolve().parent / "prod_snapshot.json"
    if not snap_path.exists():
        return False
    lead_cnt = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    folder_cnt = conn.execute("SELECT COUNT(*) FROM folders").fetchone()[0]
    if int(lead_cnt or 0) > 0 or int(folder_cnt or 0) > 0:
        return False
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False

    if conn.in_transaction:
        conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        if data.get("pipeline_stages"):
            conn.execute("DELETE FROM pipeline_stages")
        for table_name in (
            "pipeline_stages",
            "accounts",
            "folders",
            "leads",
            "calendar_events",
            "dialogs",
            "lead_events",
            "property_defs",
            "outreach_schedule",
            "snippets",
            "kv_settings",
        ):
            rows = data.get(table_name)
            if not isinstance(rows, list) or not rows:
                continue
            valid_cols = {
                r["name"]
                for r in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            }
            for row in rows:
                if not isinstance(row, dict):
                    continue
                cols = [k for k in row.keys() if k in valid_cols]
                if not cols:
                    continue
                col_list = ", ".join(f'"{c}"' for c in cols)
                placeholders = ", ".join("?" for _ in cols)
                vals = [row[c] for c in cols]
                conn.execute(
                    f'INSERT OR REPLACE INTO "{table_name}" ({col_list}) VALUES ({placeholders})',
                    vals,
                )
        conn.commit()
    finally:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")
    return True


PERSONAL_HYGIENE_ERRORS = frozenset(
    {
        "uncontacted_personal_chat_hygiene_v11",
        "pre_softugc_personal_dm_hygiene_v11",
    }
)
SNIPER_ICP_STOP_PREFIX = "Остановлено Sniper ICP-фильтром"


_TG_SCHEME_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)
_TG_DOMAIN_PREFIX_RE = re.compile(r"^(?:www\.)?(?:t\.me|telegram\.me)/", re.IGNORECASE)


def clean_tg_username(raw: str | None) -> str:
    if not raw:
        return ""
    val = str(raw).strip()
    if not val:
        return ""
    if "/" not in val and "?" not in val and "#" not in val and ":" not in val:
        return val.lstrip("@")
    val = _TG_SCHEME_PREFIX_RE.sub("", val).strip()
    val = _TG_DOMAIN_PREFIX_RE.sub("", val).strip()
    if "?" in val:
        val = val.split("?", 1)[0]
    if "#" in val:
        val = val.split("#", 1)[0]
    if "/" in val:
        val = val.split("/", 1)[0]
    return val.strip().lstrip("@")


def clean_tg_username_lookup(raw: str | None) -> str:
    return clean_tg_username(raw).lower()


def sql_norm_tg_username_expr(col: str) -> str:
    s = (
        f"replace(replace(ltrim(replace(replace(replace(replace(replace(replace(trim(lower(coalesce({col}, ''))), "
        f"'https://', ''), 'http://', ''), 'www.t.me/', ''), 'www.telegram.me/', ''), "
        f"'telegram.me/', ''), 't.me/', ''), '@'), '?', '/'), '#', '/')"
    )
    return f"ltrim(trim(CASE WHEN instr({s}, '/') > 0 THEN substr({s}, 1, instr({s}, '/') - 1) ELSE {s} END), '@')"


def is_vacancy_campaign_meta(
    name: str | None, leadgen_sources_json: str | None = None
) -> bool:
    low = str(name or "").casefold()
    if "ваканс" in low or "vacanc" in low:
        return True
    src_low = str(leadgen_sources_json or "").casefold()
    return '"vacancies"' in src_low or "'vacancies'" in src_low


def is_recipient_contacted_outreach(
    status: Any,
    current_step: Any,
    last_sent_at: Any,
    error_text: Any,
) -> bool:
    st = str(status or "").strip().lower()
    step = int(current_step or 0)
    sent = str(last_sent_at or "").strip()
    err = str(error_text or "").strip()
    if err in PERSONAL_HYGIENE_ERRORS or err.startswith(SNIPER_ICP_STOP_PREFIX):
        return False
    if st in ("replied", "in_progress"):
        return True
    if st == "completed":
        return step >= 1 or bool(sent)
    if st == "failed":
        return step >= 1 and bool(sent)
    return False


def _parse_utc_naive_dt(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    cand = raw.replace(" ", "T")
    if cand.endswith(("Z", "z")):
        cand = cand[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cand)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.replace(microsecond=0)
    except ValueError:
        pass
    if len(cand) >= 19:
        try:
            return datetime.fromisoformat(cand[:19]).replace(microsecond=0)
        except ValueError:
            return None
    return None


def is_newer_dialog_snapshot_unbacked(
    snap_preview: Any,
    snap_at: Any,
    snap_from_peer: Any,
    last_msg_text: Any,
    last_msg_at: Any,
    last_msg_dir: Any,
) -> bool:
    prev = str(snap_preview or "").strip()
    dt_snap = _parse_utc_naive_dt(snap_at)
    if not prev or dt_snap is None:
        return False
    dt_msg = _parse_utc_naive_dt(last_msg_at)
    if dt_msg is None:
        return True
    if dt_snap <= dt_msg:
        return False
    mtxt = str(last_msg_text or "").strip()
    snap_dir = "in" if int(snap_from_peer or 0) else "out"
    if (
        snap_dir == str(last_msg_dir or "").strip().lower()
        and (prev == mtxt or (len(prev) >= 120 and mtxt.startswith(prev)))
        and 0 <= (dt_snap - dt_msg).total_seconds() <= 5
    ):
        return False
    return True


CLOSED_WAITING_STATUSES = frozenset(
    {
        "lost",
        "won",
        "on_hold",
        "archived",
        "cancelled",
        "canceled",
        "signed",
        "closed",
        "done",
        "rejected",
    }
    | UNQUALIFIED_STATUS_ALIASES
)


def is_waiting_our_answer(
    last_from_peer: Any,
    lead_status: Any = None,
    airtable_status: Any = None,
) -> bool:
    """Canonical SSOT predicate: dialog/lead needs our reply.

    Returns True iff last_from_peer == 1 AND lead_status is not in
    ('lost', 'won', 'on_hold', 'archived') (including Airtable aliases).
    """
    try:
        lfp = int(last_from_peer or 0)
    except (TypeError, ValueError):
        lfp = 1 if bool(last_from_peer) else 0
    if lfp != 1:
        return False
    for raw in (lead_status, airtable_status):
        s = str(raw or "").strip()
        if not s:
            continue
        low = s.lower()
        if low in CLOSED_WAITING_STATUSES:
            return False
        norm = normalize_status(s).strip().lower()
        if norm in CLOSED_WAITING_STATUSES:
            return False
    return True


def sql_is_waiting_our_answer_expr(
    last_from_peer_col: str = "d.last_from_peer",
    lead_status_col: str = "l.status",
) -> str:
    """Canonical SQL boolean expression matching is_waiting_our_answer()."""
    closed_sql = ", ".join(f"'{st}'" for st in sorted(CLOSED_WAITING_STATUSES))
    return (
        f"(COALESCE({last_from_peer_col}, 0) = 1 "
        f"AND lower(trim(COALESCE({lead_status_col}, ''))) NOT IN ({closed_sql}))"
    )


class EnrichmentProviderSpend(TypedDict):
    provider: str
    total_usd: float
    calls: int
    hits: int


class EnrichmentSpendSummary(TypedDict):
    day: str
    total_usd: float
    calls: int
    hits: int
    by_provider: dict[str, EnrichmentProviderSpend]


def ensure_enrichment_ledger_table(conn: sqlite3.Connection) -> None:
    """Idempotently create enrichment_ledger and its (day, provider) index."""
    with locked_conn(conn):
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'enrichment_ledger'"
        ).fetchone()
        if has_table is not None:
            has_idx = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_enrichment_ledger_day_provider'"
            ).fetchone()
            if has_idx is not None:
                return
        if getattr(conn, "_is_readonly_conn", False):
            return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS enrichment_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                provider TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                lead_key TEXT NOT NULL,
                cost_usd REAL NOT NULL,
                hit INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_enrichment_ledger_day_provider
                ON enrichment_ledger(day, provider)
            """
        )


def _normalize_enrichment_day(day: str | None) -> str:
    clean = str(day or "").strip()
    return clean or utc_today()


def _normalize_enrichment_provider(provider: str) -> str:
    clean = str(provider or "").strip().lower()
    if not clean:
        raise ValueError("provider is required")
    return clean


def _coerce_hit_flag(hit: bool | int | str | None) -> int:
    if isinstance(hit, str):
        return 1 if hit.strip().lower() in ("1", "true", "yes", "hit") else 0
    return 1 if hit else 0


def record_enrichment_ledger_entry(
    conn: sqlite3.Connection,
    *,
    day: str,
    provider: str,
    endpoint: str,
    lead_key: str,
    cost_usd: float,
    hit: bool | int = 0,
    created_at: str | None = None,
    commit: bool = True,
) -> int:
    """Record a single enrichment API call in enrichment_ledger and return its row id."""
    clean_day = _normalize_enrichment_day(day)
    clean_provider = _normalize_enrichment_provider(provider)
    clean_endpoint = str(endpoint or "").strip()
    clean_lead_key = str(lead_key or "").strip()
    clean_cost = float(cost_usd if cost_usd is not None else 0.0)
    if not math.isfinite(clean_cost) or clean_cost < 0.0:
        raise ValueError("cost_usd must be a finite non-negative number")
    clean_hit = _coerce_hit_flag(hit)
    clean_created_at = (
        str(created_at).strip()
        if created_at is not None and str(created_at).strip()
        else utc_now()
    )
    with locked_conn(conn):
        ensure_enrichment_ledger_table(conn)
        cur = conn.execute(
            """
            INSERT INTO enrichment_ledger (
                day, provider, endpoint, lead_key, cost_usd, hit, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_day,
                clean_provider,
                clean_endpoint,
                clean_lead_key,
                clean_cost,
                clean_hit,
                clean_created_at,
            ),
        )
        row_id = int(cur.lastrowid or 0)
        if commit:
            conn.commit()
        return row_id


def get_enrichment_spend_for_day(
    conn: sqlite3.Connection,
    day: str,
    provider: str | None = None,
) -> float:
    """Return total USD spent in enrichment_ledger for a UTC day (all or one provider)."""
    clean_day = _normalize_enrichment_day(day)
    clean_provider = str(provider).strip().lower() if provider is not None else ""
    with locked_conn(conn):
        if clean_provider:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(cost_usd), 0.0)
                FROM enrichment_ledger
                WHERE day = ? AND provider = ?
                """,
                (clean_day, clean_provider),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(cost_usd), 0.0)
                FROM enrichment_ledger
                WHERE day = ?
                """,
                (clean_day,),
            ).fetchone()
    return round(float(row[0] or 0.0), 8) if row is not None else 0.0


def list_enrichment_spend_summary(
    conn: sqlite3.Connection,
    day: str,
) -> EnrichmentSpendSummary:
    """Return daily enrichment spend summary with total_usd, calls, hits, and by_provider."""
    clean_day = _normalize_enrichment_day(day)
    with locked_conn(conn):
        rows = conn.execute(
            """
            SELECT
                provider,
                COALESCE(SUM(cost_usd), 0.0),
                COUNT(*),
                COALESCE(SUM(CASE WHEN hit != 0 THEN 1 ELSE 0 END), 0)
            FROM enrichment_ledger
            WHERE day = ?
            GROUP BY provider
            ORDER BY provider ASC
            """,
            (clean_day,),
        ).fetchall()

    by_provider: dict[str, EnrichmentProviderSpend] = {}
    total_usd = 0.0
    total_calls = 0
    total_hits = 0
    for row in rows:
        prov = str(row[0] or "").strip().lower()
        raw_usd = float(row[1] or 0.0)
        prov_calls = int(row[2] or 0)
        prov_hits = int(row[3] or 0)
        by_provider[prov] = {
            "provider": prov,
            "total_usd": round(raw_usd, 8),
            "calls": prov_calls,
            "hits": prov_hits,
        }
        total_usd += raw_usd
        total_calls += prov_calls
        total_hits += prov_hits

    return {
        "day": clean_day,
        "total_usd": round(total_usd, 8),
        "calls": total_calls,
        "hits": total_hits,
        "by_provider": by_provider,
    }


DEFAULT_MEDIA_SNIPPETS: tuple[dict[str, Any], ...] = (
    {
        "shortcut": "/videos-macro",
        "title": "Отправить пакет видосов + статус videos_sent + Snooze 24ч",
        "body": (
            "Привет, {name}! Отправляю подборку роликов SoftUGC — живые примеры форматов, "
            "которые сейчас дают максимальный охват и заявки. "
            "Видео-папка: https://drive.google.com/drive/folders/1EhiDsB4E4AJ6sgpn5_TcXBk0ObHyw212 . "
            "Посмотрите пару примеров и напишите, какой формат лучше зайдёт для {company}."
        ),
        "attachments": [],
        "macro_actions": {
            "set_video_status": "videos_sent",
            "snooze_hours": 24,
            "snooze_cancel_on_reply": True,
        },
    },
    {
        "shortcut": "/cases",
        "title": "Кейсы SoftUGC (gutz156 + kurilozakutilo)",
        "body": (
            "Актуальные кейсы SoftUGC:\n"
            "• gutz156 (faceless под США): 183,5 млн просмотров за 90 дней, 241K подписчиков с нуля, "
            "94,8% холодный охват, $30K/мес выручки.\n"
            "• kurilozakutilo (под ключ): 90 AI-роликов/мес, охваты ×2, просмотры ×3, 0 часов владельца на контент.\n"
            "Витрина и PDF: https://tmxfy.github.io/"
        ),
        "attachments": [],
        "macro_actions": None,
    },
    {
        "shortcut": "/pricing",
        "title": "Тарифы SoftUGC",
        "body": (
            "Привет, {name}! По формату работы SoftUGC для {company}:\n"
            "• Пилотный пакет — от $1,500/мес (поток AI UGC / Reels под ключ с тестом гипотез).\n"
            "• Выделенный продакшен-конвейер — от $2,800/мес (полный цикл с командой и аналитикой).\n"
            "Какой вариант ближе для старта?"
        ),
        "attachments": [],
        "macro_actions": None,
    },
    {
        "shortcut": "/call",
        "title": "Созвон 15 мин (SoftUGC)",
        "body": (
            "Привет, {name}! Предлагаю созвониться на 10–15 минут: покажу на примере {company}, "
            "как устроен конвейер SoftUGC и какие ролики сейчас быстрее всего окупаются. "
            "Когда удобнее — сегодня после 15:00 или завтра утром?"
        ),
        "attachments": [],
        "macro_actions": None,
    },
)


def seed_default_media_snippets(conn: sqlite3.Connection) -> None:
    """Idempotently seed default SoftUGC media snippets when media_snippets is empty."""
    now = utc_now()
    for item in DEFAULT_MEDIA_SNIPPETS:
        macro_val = (
            json.dumps(item["macro_actions"], ensure_ascii=False)
            if item.get("macro_actions") is not None
            else None
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO media_snippets (
                shortcut, title, body, attachments_json, macro_actions_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                item["shortcut"],
                item["title"],
                item["body"],
                json.dumps(item.get("attachments") or [], ensure_ascii=False),
                macro_val,
                now,
            ),
        )
    conn.commit()


def _normalize_company_domain(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        from urllib.parse import urlparse

        host = (urlparse(text).hostname or "").strip().lower()
    else:
        host = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return host.rstrip(".")


def _serialize_json_text(val: Any) -> str:
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    raw = str(val or "").strip()
    return raw if raw else "{}"


def upsert_company(
    conn: sqlite3.Connection,
    company_row: dict[str, Any],
    *,
    commit: bool = True,
) -> str:
    """Idempotently upsert a company record into `companies` keyed by normalized domain."""
    domain = _normalize_company_domain(company_row.get("domain"))
    if not domain:
        raise ValueError("company_row['domain'] must be a non-empty domain")
    now = utc_now()
    name = str(company_row.get("name") or "").strip()
    vertical = str(company_row.get("vertical") or "").strip()
    geo = str(company_row.get("geo") or "").strip()
    freshness_passed = 1 if company_row.get("freshness_passed") else 0
    freshness_json = _serialize_json_text(company_row.get("freshness_json"))
    organic_gap_json = _serialize_json_text(company_row.get("organic_gap_json"))
    budget_proof = str(company_row.get("budget_proof") or "").strip()
    active_dm_count = max(0, int(safe_int(company_row.get("active_dm_count"), 0) or 0))
    created_at = str(company_row.get("created_at") or "").strip() or now
    updated_at = str(company_row.get("updated_at") or "").strip() or now
    with locked_conn(conn):
        conn.execute(
            """
            INSERT INTO companies (
                domain, name, vertical, geo, freshness_passed, freshness_json,
                organic_gap_json, budget_proof, active_dm_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                name = excluded.name,
                vertical = excluded.vertical,
                geo = excluded.geo,
                freshness_passed = excluded.freshness_passed,
                freshness_json = excluded.freshness_json,
                organic_gap_json = excluded.organic_gap_json,
                budget_proof = excluded.budget_proof,
                active_dm_count = excluded.active_dm_count,
                created_at = COALESCE(NULLIF(companies.created_at, ''), excluded.created_at),
                updated_at = excluded.updated_at
            """,
            (
                domain,
                name,
                vertical,
                geo,
                freshness_passed,
                freshness_json,
                organic_gap_json,
                budget_proof,
                active_dm_count,
                created_at,
                updated_at,
            ),
        )
        if commit:
            conn.commit()
    return domain


def _normalize_wa_cache_e164(phone_e164: str | None) -> str:
    import re as _re

    digits = _re.sub(r"\D", "", str(phone_e164 or ""))
    return f"+{digits}" if digits else ""


def get_wa_number_cache(conn: sqlite3.Connection, phone_e164: str | None) -> dict[str, Any] | None:
    """Return cached 1x WhatsApp check-exists result for normalized E.164 number, or None."""
    norm = _normalize_wa_cache_e164(phone_e164)
    if not norm:
        return None
    with locked_conn(conn):
        row = conn.execute(
            """
            SELECT phone_e164, exists_on_wa, wa_jid, checked_at, source_session
            FROM whatsapp_number_cache
            WHERE phone_e164 = ?
            """,
            (norm,),
        ).fetchone()
    if row is None:
        return None
    return {
        "phone_e164": str(row[0]),
        "exists_on_wa": bool(row[1]),
        "wa_jid": str(row[2]) if row[2] is not None else None,
        "checked_at": str(row[3] or ""),
        "source_session": str(row[4]) if row[4] is not None else None,
    }


def upsert_wa_number_cache(
    conn: sqlite3.Connection,
    phone_e164: str,
    exists_on_wa: bool,
    *,
    wa_jid: str | None = None,
    source_session: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Persist a 1x WhatsApp check-exists result forever in whatsapp_number_cache."""
    norm = _normalize_wa_cache_e164(phone_e164)
    if not norm:
        raise ValueError("phone_e164 must contain digits")
    checked_at = utc_now()
    clean_jid = str(wa_jid or "").strip() or None
    clean_sess = str(source_session or "").strip() or None
    with locked_conn(conn):
        conn.execute(
            """
            INSERT OR REPLACE INTO whatsapp_number_cache (
                phone_e164, exists_on_wa, wa_jid, checked_at, source_session
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (norm, 1 if exists_on_wa else 0, clean_jid, checked_at, clean_sess),
        )
        if commit:
            conn.commit()
    return {
        "phone_e164": norm,
        "exists_on_wa": bool(exists_on_wa),
        "wa_jid": clean_jid,
        "checked_at": checked_at,
        "source_session": clean_sess,
    }




