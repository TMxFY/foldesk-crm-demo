from __future__ import annotations

import asyncio
import calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from app.db import (
    INBOX_MEDIA_DIR,
    ROOT,
    UNQUALIFIED_STATUS_ALIASES,
    _ensure_column,
    as_dict,
    clean_tg_username_lookup,
    locked_conn,
    sql_norm_tg_username_expr,
    utc_now,
)
from app.digest import (
    _check_lead_or_recipient_backing,
    _norm_ts,
    is_closed_lead_status,
    is_ineligible_reply_notify_peer,
)

logger = logging.getLogger(__name__)

HOT_INTENTS: frozenset[str] = frozenset(
    {"hot_positive", "pricing_question", "demo_request"}
)
VALID_INTENTS: frozenset[str] = frozenset(
    {
        "hot_positive",
        "pricing_question",
        "demo_request",
        "objection",
        "later_ooo",
        "not_interested",
        "noise",
    }
)
VALID_DRAFT_MODES: frozenset[str] = frozenset(
    {"draft", "the_go", "price_deflect", "calm_bump"}
)
GHOSTING_EXCLUDED_STAGES: frozenset[str] = (
    frozenset(
        {
            "won",
            "lost",
            "call_booked",
            "call_scheduled",
            "signed",
            "cancelled",
            "canceled",
            "closed won",
            "closed lost",
            "call scheduled",
            "call booked",
        }
    )
    | UNQUALIFIED_STATUS_ALIASES
)

# Defensive legacy brand guard (Sacred Rule 1: SoftUGC only).
_LEGACY_CREATOROS_RE = re.compile(r"\bCreator\s*OS\b|creatoros", re.IGNORECASE)

# @Dre_Ghost_ Anti-Needy banned phrases (EN + RU).
ANTI_NEEDY_BANNED_PATTERNS: tuple[str, ...] = (
    "just checking in",
    "just following up",
    "checking back in",
    "would love to",
    "i'd love to",
    "id love to",
    "no worries if not",
    "no worries at all",
    "hope this finds you well",
    "hope you're doing well",
    "sorry to bother",
    "hate to bother",
    "bumping this up",
    "touching base",
    "просто напоминаю о себе",
    "напоминаю о себе",
    "извините за беспокойство",
    "если не актуально, ничего страшного",
    "не сочтите за навязчивость",
)

_ANTI_NEEDY_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (phrase, re.compile(re.escape(phrase), re.IGNORECASE))
    for phrase in ANTI_NEEDY_BANNED_PATTERNS
)

# Internal cost / raw DM price-dump patterns forbidden in client replies.
_PRICE_DUMP_RE = re.compile(
    r"(?:\$\s*\d[\d,]*(?:\s*[-–]\s*\$?\d[\d,]*)?\s*(?:/\s*(?:mo|month|video|reel|min)|per\s+(?:video|reel|month))|"
    r"\b\d{3,6}\s*(?:₽|руб|rub)\s*/\s*(?:ролик|видео|шт)|"
    r"600\s*₽|0[.,]5\s*\$)",
    re.IGNORECASE,
)

# --- Intent classification patterns (RU + EN) ---

_HARD_DNC_RE = re.compile(
    r"(?:\bunsubscribe\b|\bremove\s+me\b|\bplease\s+stop\b|"
    r"\bstop\s+(?:messaging|writing|texting|contacting|spamming|spam)\b|"
    r"\bdon'?t\s+(?:message|write|contact|text|reach\s+out)\b|"
    r"\bwrong\s+(?:person|number|chat)\b|\bspam\b|"
    r"отпиш|удалите\s+мой|не\s+пиши(?:те)?|больше\s+не\s+пиш|не\s+беспокой|спам)",
    re.IGNORECASE,
)

_SOFT_NOT_INTERESTED_RE = re.compile(
    r"(?:\bnot\s+interested\b|\bno\s+thanks?\b|\bno,\s*thank\s+you\b|"
    r"\bdon'?t\s+need\b|\bdont\s+need\b|\bno\s+need\b|"
    r"\bhard\s+pass\b|\bpass\s+for\s+now\b|\bwe(?:'re|\s+are)\s+good\b|"
    r"\bnot\s+a\s+fit\b|\bnot\s+looking\b|"
    r"не\s*интересн|не\s*актуальн|не\s+надо|не\s+нужн|"
    r"спасибо[,\s]+нет|нет[,\s]+спасибо|не\s+подходит|отказ|мимо)",
    re.IGNORECASE,
)

_OOO_RETURN_RE = re.compile(
    r"(?:\bout\s+of\s+(?:the\s+)?office\b|\booo\b|"
    r"\bon\s+(?:vacation|holiday|leave|pto)\b|\baway\s+until\b|"
    r"\bback\s+(?:on|in|after)\b|\breturning\s+(?:on|in|after)\b|"
    r"\b(?:reach\s+out|circle\s+back|touch\s+base|ping\s+me|follow\s+up|message\s+me)\s+(?:again\s+)?(?:in|on|after|next)\b|"
    r"\b(?:next\s+month|next\s+week|next\s+quarter|after\s+the\s+holidays|later\s+this\s+month)\b|"
    r"\bnot\s+right\s+now\b|\btoo\s+busy\s+(?:right\s+now|atm|this\s+week)\b|"
    r"\bin\s+\d+\s*(?:days?|weeks?|months?)\b|"
    r"в\s+отпуск|на\s+отдых|в\s+командировк|вне\s+офиса|вернусь|"
    r"буду\s+после|напиши(?:те)?\s+(?:после|через|позже|в\s+следующ|на\s+следующ)|"
    r"давай(?:те)?\s+(?:после|через|позже|в\s+следующ|на\s+следующ)|"
    r"сейчас\s+(?:нет\s+времени|загружен|занят|не\s+до\s+этого)|"
    r"позже\s+верн|через\s+(?:недел|месяц|\d+\s*(?:дн|нед|мес)))",
    re.IGNORECASE,
)

_BACK_FROM_VACATION_RE = re.compile(
    r"(?:\bback\s+from\s+(?:vacation|holiday|ooo|trip)\b|вернул(?:ся|ась|ись)\s+(?:из|с)\s+(?:отпуск|отдых))",
    re.IGNORECASE,
)

_DEMO_REQUEST_RE = re.compile(
    r"(?:\b(?:send|show|share|see|drop|link|give)\b.{0,35}\b(?:demo|demos|examples?|samples?|reels?|videos?|portfolio|cases?|case\s+stud(?:y|ies)|deck|work|proofs?)\b|"
    r"\b(?:send|show|share)\s+proofs?\b|"
    r"\byou\s+can\s+share\b|\bshare\s+(?:it|them|those)\b|"
    r"\b(?:send|give)\s+(?:me\s+)?a\s+look\b|"
    r"\b(?:examples?|demos?|samples?|videos?|reels?|proofs?)\s*\?|"
    r"\b(?:demo\s+reels?|3\s+demos?|video\s+examples?|case\s+studies|show\s+me|send\s+(?:it|them|over|the\s+examples?|demo|reels?))\b|"
    r"\b(?:want|would\s+like|can\s+i)\s+to\s+see\b|"
    r"(?:есть|пришл(?:и|ите)|скин(?:ь|ьте)|покаж(?:и|ите)|кидай(?:те)?|вышл(?:и|ите)).{0,35}(?:пример\w*|ролик\w*|видео|видос\w*|демо|кейс\w*|портфолио|рилс\w*|работ\w*|презентац\w*|материал\w*|пруф\w*)|"
    r"(?:хочу|можно|интересно)\s+посмотреть.{0,30}(?:пример|демо|ролик|видос|кейс|портфолио|рилс)|"
    r"\b(?:портфолио|кейсы|примеры\s+работ|демо\s*рилс)\b)",
    re.IGNORECASE,
)

_PRICING_QUESTION_RE = re.compile(
    r"(?:\bhow\s+much\b|\bwhat(?:'s|s|\s+is|\s+are)\s+(?:the\s+|your\s+)?(?:price|pricing|cost|rates?|fees?|packages?|retainer|budget)\b|"
    r"\bpricing\b|\bprice\s+(?:list|range|sheet|tier|per)?\b|^\s*prices?\s*[?.!]*\s*$|\bprices\b|\bwhat\s+do\s+you\s+charge\b|"
    r"\bhow\s+much\s+(?:will|would|do)\s+i\s+pay\b|"
    r"\bcost\s+per\s+(?:video|reel|month)\b|\bballpark\b|"
    r"\b(?:rates?|cost|budget|fee|packages?)\b[^.!?\n]{0,30}\?|"
    r"сколько\s+стоит|скок\s+стоит|поч[её]м|какая\s+(?:цена|стоимость)|"
    r"какой\s+(?:прайс|бюджет|чек|тариф)|прайс|стоимост|расценк|"
    r"по\s+(?:цене|стоимости|бюджету|условиям)|тариф|жду\s+кп|скинь(?:те)?\s+кп|коммерческое\s+предложение)",
    re.IGNORECASE,
)

_HOT_POSITIVE_RE = re.compile(
    r"(?:\blet'?s\s+(?:talk|chat|hop\s+on|jump\s+on|book|schedule|connect|do\s+a\s+call|set\s+up|run\s+a\s+test|try|go)\b|"
    r"\b(?:book|schedule)\s+(?:a\s+)?(?:call|meeting|chat|15|demo)\b|"
    r"\bquick\s+(?:call|15|chat)\b|\b15\s*min(?:ute)?s?\b|\bcal\.com\b|\bcalendly\b|"
    r"\binterested\b|\bsounds\s+(?:good|great|interesting|awesome|solid|fire)\b|"
    r"\byes[\s,!.]*(?:please|sure|definitely|let'?s(?:\s+go)?|go\s+ahead|send|tell\s+me|we\s+are|i\s+am|could\s+you)\b|"
    r"^\s*(?:yes|yeah|yep|yup|sure|oui|да|давай|давайте|конечно)[\s!.,?]*$|"
    r"\bwhy\s+not\b|\bgo\s+ahead\b|"
    r"\bhow\s+does\s+(?:it|this)\s+work\b|\bhow\s+(?:it|this)\s+works\b|"
    r"\bwhat\s+(?:will|do)\s+you\s+do\b|\bexplain\s+(?:better|more|how)\b|^\s*how\s*\??\s*$|"
    r"\btell\s+me\s+more\b|\bmore\s+(?:info|details)\b|\bwe(?:'re|\s+are)\s+looking\s+for\b|"
    r"\bopen\s+to\b|\bdown\s+to\b|\bcount\s+me\s+in\b|\bsend\s+your\s+link\b|"
    r"\bwhen\s+are\s+you\s+(?:free|available)\b|\bworks\s+for\s+me\b|"
    r"интересно|актуально|давай(?:те)?\s+(?:созвон|пообщаемся|обсудим|поговорим|посмотрим|попробуем|на\s+созвон)|"
    r"созвон|готов(?:ы)?\s+(?:обсудить|посмотреть|созвониться|протестировать)|"
    r"расскажи(?:те)?\s+(?:подробнее|детальнее|больше)|подробнее|"
    r"звучит\s+(?:круто|интересно|отлично|хорошо)|как\s+раз\s+ищем|"
    r"нужны\s+(?:креативы|ролики|ugc|видео)|когда\s+(?:удобно|сможешь|можем)|кидай(?:те)?\s+ссылку)",
    re.IGNORECASE,
)

_OBJECTION_RE = re.compile(
    r"(?:\balready\s+have\b|\bin-?house\b|\bwe\s+do\s+it\s+ourselves\b|"
    r"\btoo\s+expensive\b|\bover\s+(?:our\s+)?budget\b|\bno\s+budget\b|"
    r"\bnot\s+sure\s+about\s+ai\b|\bai\s+looks\s+(?:fake|weird|uncanny|bad|robotic)\b|"
    r"\bwe\s+tried\s+ai\b|\bworking\s+with\s+an?\s+agency\b|\bhave\s+an?\s+(?:agency|team|creators?)\b|"
    r"\bdoes\s+it\s+convert\b|\bnot\s+convinced\b|\bskeptical\b|"
    r"уже\s+есть\s+(?:агентство|команда|креатор|продакшн|подрядчик)|"
    r"делаем\s+сами|инхаус|своя\s+команда|слишком\s+дорого|\bдорого\b|"
    r"нет\s+бюджета|не\s+верим\s+в\s+(?:ии|ai|нейросет)|"
    r"выглядит\s+(?:искусственно|фейково|криво|палевно)|пробовали\s+(?:ии|ai|нейро)|сомнева)",
    re.IGNORECASE,
)

_EN_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_RU_MONTHS: dict[str, int] = {
    "янв": 1,
    "январ": 1,
    "фев": 2,
    "феврал": 2,
    "мар": 3,
    "март": 3,
    "апр": 4,
    "апрел": 4,
    "май": 5,
    "мая": 5,
    "мае": 5,
    "июн": 6,
    "июл": 7,
    "авг": 8,
    "август": 8,
    "сен": 9,
    "сент": 9,
    "сентябр": 9,
    "окт": 10,
    "октябр": 10,
    "ноя": 11,
    "ноябр": 11,
    "дек": 12,
    "декабр": 12,
}

_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(0?[1-9]|1[0-2])-(0?[1-9]|[12]\d|3[01])\b")
_DMY_DOT_RE = re.compile(r"\b(0?[1-9]|[12]\d|3[01])\.(0?[1-9]|1[0-2])(?:\.(20\d{2}|\d{2}))?\b")
_EN_MONTH_DAY_RE = re.compile(
    r"\b(" + "|".join(_EN_MONTHS.keys()) + r")\.?\s+(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?(?:,?\s*(20\d{2}))?\b",
    re.IGNORECASE,
)
_EN_DAY_MONTH_RE = re.compile(
    r"\b(0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?\s+(?:of\s+)?(" + "|".join(_EN_MONTHS.keys()) + r")\.?(?:,?\s*(20\d{2}))?\b",
    re.IGNORECASE,
)
_RU_DAY_MONTH_RE = re.compile(
    r"\b(0?[1-9]|[12]\d|3[01])\s+([а-яё]{3,10})(?:\s+(20\d{2}))?\b",
    re.IGNORECASE,
)
_REL_EN_RE = re.compile(r"\bin\s+(\d{1,3})\s+(days?|weeks?|months?)\b", re.IGNORECASE)
_REL_RU_RE = re.compile(
    r"через\s+(\d{1,3})\s+(дн(?:я|ей)?|день|недел(?:ю|и|ь)?|месяц(?:а|ев)?|мес)\b",
    re.IGNORECASE,
)
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")


def _is_readonly_sqlite(conn: sqlite3.Connection | None) -> bool:
    if conn is None:
        return True
    ro_cached = getattr(conn, "_is_readonly_conn", None)
    if ro_cached is True:
        return True
    try:
        row = conn.execute("PRAGMA query_only").fetchone()
        if row and int(row[0] or 0):
            return True
    except sqlite3.Error:
        return True
    return False


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _parse_utc_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (
            value.astimezone(timezone.utc)
            if value.tzinfo is not None
            else value.replace(tzinfo=timezone.utc)
        )
    raw = str(value).strip()
    if not raw:
        return None
    iso_cand = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(iso_cand)
    except ValueError:
        norm = _norm_ts(raw)
        if not norm:
            return None
        try:
            dt = datetime.fromisoformat(norm)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        last_day = calendar.monthrange(year, month)[1]
        return date(year, month, min(day, last_day))
    except ValueError:
        return None


def _resolve_yearless_date(month: int, day: int, ref: date) -> date | None:
    cand = _safe_date(ref.year, month, day)
    if cand is None:
        return None
    if cand < ref:
        return _safe_date(ref.year + 1, month, day)
    return cand


def _extract_ooo_return_date(text: str, *, reference_date: date | None = None) -> str | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    ref = reference_date or datetime.now(timezone.utc).date()

    m = _ISO_DATE_RE.search(raw)
    if m:
        dt = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if dt is not None:
            return dt.isoformat()

    m = _DMY_DOT_RE.search(raw)
    if m:
        d_val, m_val, y_raw = int(m.group(1)), int(m.group(2)), m.group(3)
        if y_raw:
            y_val = int(y_raw) + 2000 if len(y_raw) == 2 else int(y_raw)
            dt = _safe_date(y_val, m_val, d_val)
        else:
            dt = _resolve_yearless_date(m_val, d_val, ref)
        if dt is not None:
            return dt.isoformat()

    m = _EN_MONTH_DAY_RE.search(raw)
    if m:
        m_val = _EN_MONTHS.get(m.group(1).lower())
        d_val = int(m.group(2))
        y_raw = m.group(3)
        if m_val:
            dt = _safe_date(int(y_raw), m_val, d_val) if y_raw else _resolve_yearless_date(m_val, d_val, ref)
            if dt is not None:
                return dt.isoformat()

    m = _EN_DAY_MONTH_RE.search(raw)
    if m:
        d_val = int(m.group(1))
        m_val = _EN_MONTHS.get(m.group(2).lower())
        y_raw = m.group(3)
        if m_val:
            dt = _safe_date(int(y_raw), m_val, d_val) if y_raw else _resolve_yearless_date(m_val, d_val, ref)
            if dt is not None:
                return dt.isoformat()

    m = _RU_DAY_MONTH_RE.search(raw)
    if m:
        d_val = int(m.group(1))
        mon_tok = m.group(2).lower()
        y_raw = m.group(3)
        m_val = None
        for prefix, num in _RU_MONTHS.items():
            if mon_tok.startswith(prefix):
                m_val = num
                break
        if m_val:
            dt = _safe_date(int(y_raw), m_val, d_val) if y_raw else _resolve_yearless_date(m_val, d_val, ref)
            if dt is not None:
                return dt.isoformat()

    m = _REL_EN_RE.search(raw)
    if m:
        qty = max(1, min(365, int(m.group(1))))
        unit = m.group(2).lower()
        mult = 30 if unit.startswith("month") else (7 if unit.startswith("week") else 1)
        return (ref + timedelta(days=qty * mult)).isoformat()

    m = _REL_RU_RE.search(raw)
    if m:
        qty = max(1, min(365, int(m.group(1))))
        unit = m.group(2).lower()
        mult = 30 if unit.startswith("мес") else (7 if unit.startswith("нед") else 1)
        return (ref + timedelta(days=qty * mult)).isoformat()

    low = raw.lower()
    if re.search(r"\bnext\s+week\b|на\s+следующей\s+неделе|через\s+неделю", low):
        return (ref + timedelta(days=7)).isoformat()
    if re.search(r"\bnext\s+month\b|в\s+следующем\s+месяце|через\s+месяц", low):
        return (ref + timedelta(days=30)).isoformat()
    if re.search(r"\bnext\s+quarter\b|в\s+следующем\s+квартале", low):
        return (ref + timedelta(days=90)).isoformat()
    if re.search(r"\btomorrow\b|завтра", low):
        return (ref + timedelta(days=1)).isoformat()

    return None


def _normalize_date_str(raw: Any) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    m = _ISO_DATE_RE.search(s)
    if m:
        dt = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return dt.isoformat() if dt else None
    return None


def ensure_ai_inbox_columns(conn: sqlite3.Connection | None) -> None:
    """Safely add Wave C AI Inbox columns to dialogs/leads/messages, skipping cleanly on read-only DBs."""
    if conn is None:
        return
    if getattr(conn, "_ai_inbox_cols_ready", False):
        return
    if _is_readonly_sqlite(conn):
        if getattr(conn, "_is_readonly_conn", False):
            try:
                conn._ai_inbox_cols_ready = True  # type: ignore[attr-defined]
            except Exception:
                pass
        return
    assert conn is not None
    was_in_tx = bool(getattr(conn, "in_transaction", False))
    try:
        added = False
        if _table_exists(conn, "dialogs"):
            have_d = {r[1] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()}
            for col, ddl in (
                ("ai_intent", "TEXT"),
                ("ai_intent_confidence", "REAL"),
                ("ai_intent_updated_at", "TEXT"),
                ("sla_alerted_at", "TEXT"),
                ("ooo_return_date", "TEXT"),
            ):
                if col not in have_d:
                    _ensure_column(conn, "dialogs", col, ddl)
                    added = True

        if _table_exists(conn, "leads"):
            have_l = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
            for col, ddl in (
                ("snooze_until", "TEXT"),
                ("snooze_cancel_on_reply", "INTEGER DEFAULT 1"),
                ("do_not_contact", "INTEGER DEFAULT 0"),
                ("video_status", "TEXT DEFAULT 'none'"),
            ):
                if col not in have_l:
                    _ensure_column(conn, "leads", col, ddl)
                    added = True

        if _table_exists(conn, "messages"):
            have_m = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
            for col, ddl in (
                ("transcript_text", "TEXT"),
                ("transcript_status", "TEXT"),
                ("transcript_engine", "TEXT"),
            ):
                if col not in have_m:
                    _ensure_column(conn, "messages", col, ddl)
                    added = True

        if added and not was_in_tx and conn.in_transaction:
            conn.commit()
        if (
            _table_exists(conn, "dialogs")
            and _table_exists(conn, "leads")
            and _table_exists(conn, "messages")
        ):
            try:
                conn._ai_inbox_cols_ready = True  # type: ignore[attr-defined]
            except Exception:
                pass
    except sqlite3.OperationalError as exc:
        if "readonly" in str(exc).lower():
            return
        raise


def _classify_deterministic(text: str) -> dict[str, Any]:
    raw = str(text or "").replace("\u2019", "'").replace("\u2018", "'").strip()
    if not raw:
        return {
            "intent": "noise",
            "confidence": 0.95,
            "ooo_return_date": None,
            "is_hot": False,
        }

    # Pure punctuation / emoji / single-char reaction
    alnum = re.sub(r"[^A-Za-zА-Яа-яЁё0-9]+", "", raw)
    if len(alnum) <= 1:
        return {
            "intent": "noise",
            "confidence": 0.95,
            "ooo_return_date": None,
            "is_hot": False,
        }

    has_hard_dnc = bool(_HARD_DNC_RE.search(raw))
    if has_hard_dnc:
        return {
            "intent": "not_interested",
            "confidence": 0.96,
            "ooo_return_date": None,
            "is_hot": False,
        }

    has_ooo = bool(_OOO_RETURN_RE.search(raw)) and not bool(_BACK_FROM_VACATION_RE.search(raw))
    ooo_date = _extract_ooo_return_date(raw) if has_ooo else None
    has_soft_no = bool(_SOFT_NOT_INTERESTED_RE.search(raw))

    # Soft timing deferral ("not right now, ping me in May / after 15.05") -> later_ooo
    if has_ooo and (ooo_date is not None or not has_soft_no):
        return {
            "intent": "later_ooo",
            "confidence": 0.92 if ooo_date else 0.86,
            "ooo_return_date": ooo_date,
            "is_hot": False,
        }

    if has_soft_no:
        return {
            "intent": "not_interested",
            "confidence": 0.92,
            "ooo_return_date": None,
            "is_hot": False,
        }

    # Hot buying signals (ordered: explicit pricing -> demo request -> general hot positive)
    has_pricing = bool(_PRICING_QUESTION_RE.search(raw))
    has_demo = bool(_DEMO_REQUEST_RE.search(raw))
    has_hot = bool(_HOT_POSITIVE_RE.search(raw))

    if has_pricing:
        return {
            "intent": "pricing_question",
            "confidence": 0.92,
            "ooo_return_date": None,
            "is_hot": True,
        }

    if has_demo:
        return {
            "intent": "demo_request",
            "confidence": 0.91,
            "ooo_return_date": None,
            "is_hot": True,
        }

    if has_hot:
        return {
            "intent": "hot_positive",
            "confidence": 0.90,
            "ooo_return_date": None,
            "is_hot": True,
        }

    if _OBJECTION_RE.search(raw):
        return {
            "intent": "objection",
            "confidence": 0.87,
            "ooo_return_date": None,
            "is_hot": False,
        }

    return {
        "intent": "noise",
        "confidence": 0.55,
        "ooo_return_date": None,
        "is_hot": False,
    }


def classify_incoming_intent(text: str, *, llm_fn=None) -> dict[str, Any]:
    """Deterministic RU/EN intent triage with optional non-blocking LLM refinement. Never throws."""
    try:
        result = _classify_deterministic(text)
    except Exception as exc:
        logger.debug("Deterministic intent triage fallback: %s", exc)
        result = {
            "intent": "noise",
            "confidence": 0.0,
            "ooo_return_date": None,
            "is_hot": False,
        }

    if llm_fn is not None and str(text or "").strip() and float(result.get("confidence") or 0.0) < 0.85:
        try:
            raw_out = llm_fn(str(text))
            parsed: dict[str, Any] | None = None
            if isinstance(raw_out, dict):
                parsed = raw_out
            elif isinstance(raw_out, str) and raw_out.strip():
                stripped = raw_out.strip()
                if stripped.startswith("{"):
                    cand = json.loads(stripped)
                    if isinstance(cand, dict):
                        parsed = cand
                elif stripped.lower() in VALID_INTENTS:
                    parsed = {"intent": stripped.lower(), "confidence": 0.85}

            if isinstance(parsed, dict):
                cand_intent = str(parsed.get("intent") or "").strip().lower()
                if cand_intent in VALID_INTENTS:
                    try:
                        cand_conf = float(parsed.get("confidence", 0.85))
                    except (TypeError, ValueError):
                        cand_conf = 0.85
                    cand_conf = max(0.0, min(1.0, round(cand_conf, 3)))
                    cand_ooo = _normalize_date_str(parsed.get("ooo_return_date")) or result.get("ooo_return_date")
                    if cand_intent == "later_ooo" and not cand_ooo:
                        cand_ooo = _extract_ooo_return_date(str(text))
                    return {
                        "intent": cand_intent,
                        "confidence": cand_conf,
                        "ooo_return_date": cand_ooo if cand_intent == "later_ooo" else None,
                        "is_hot": cand_intent in HOT_INTENTS,
                    }
        except Exception as exc:
            logger.debug("Optional LLM intent refinement failed safely: %s", exc)

    return result


def _resolve_dialog_lead_ids(conn: sqlite3.Connection, dlg: dict[str, Any]) -> list[int]:
    lead_ids: list[int] = []
    seen: set[int] = set()
    if dlg.get("lead_id") is not None:
        lid = int(dlg["lead_id"])
        lead_ids.append(lid)
        seen.add(lid)
    if not _table_exists(conn, "leads"):
        return lead_ids

    clauses: list[str] = ["dialog_id = ?"]
    params: list[Any] = [int(dlg["id"])]
    if dlg.get("peer_id") is not None:
        clauses.append("telegram_user_id = ?")
        params.append(int(dlg["peer_id"]))
    uname = clean_tg_username_lookup(dlg.get("username"))
    if uname:
        clauses.append(f"(username IS NOT NULL AND {sql_norm_tg_username_expr('username')} = ?)")
        params.append(uname)
    phone_digits = re.sub(r"\D", "", str(dlg.get("phone") or ""))
    if len(phone_digits) >= 7:
        sql_phone_expr = (
            "substr(replace(replace(replace(replace(replace(phone, '+', ''), ' ', ''), '-', ''), '(', ''), ')', ''), -15)"
        )
        clauses.append(f"(phone IS NOT NULL AND {sql_phone_expr} = ?)")
        params.append(phone_digits[-15:])

    for row in conn.execute(
        f"SELECT id FROM leads WHERE {' OR '.join(clauses)}",
        params,
    ).fetchall():
        lid = int(row["id"])
        if lid not in seen:
            lead_ids.append(lid)
            seen.add(lid)
    return lead_ids


def _record_event_quiet(
    conn: sqlite3.Connection,
    lead_id: int,
    event_type: str,
    title: str,
    meta: dict[str, Any],
    now: str,
) -> None:
    try:
        if not _table_exists(conn, "lead_events"):
            return
        conn.execute(
            """
            INSERT INTO lead_events (lead_id, event_type, title, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (int(lead_id), event_type, title, json.dumps(meta, ensure_ascii=False), now),
        )
    except Exception as exc:
        logger.debug("record lead event skipped: %s", exc)


def apply_intent_side_effects(
    conn: sqlite3.Connection,
    dialog_id: int,
    intent_result: dict[str, Any],
    *,
    now_iso: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Persist ai_intent on dialogs and apply DNC / OOO snooze side effects."""
    did = int(dialog_id)
    intent = str((intent_result or {}).get("intent") or "noise").strip().lower()
    if intent not in VALID_INTENTS:
        intent = "noise"
    try:
        confidence = max(0.0, min(1.0, float((intent_result or {}).get("confidence") or 0.0)))
    except (TypeError, ValueError):
        confidence = 0.0
    ooo_return_date = _normalize_date_str((intent_result or {}).get("ooo_return_date"))
    is_hot = intent in HOT_INTENTS
    now = str(now_iso or utc_now())

    if _is_readonly_sqlite(conn):
        return {
            "ok": False,
            "skipped": "readonly",
            "dialog_id": did,
            "intent": intent,
            "confidence": confidence,
            "is_hot": is_hot,
            "ooo_return_date": ooo_return_date,
            "dnc_marked": False,
            "stopped_recipients": 0,
            "snooze_until": None,
            "waiting_videos_marked": False,
            "lead_ids": [],
        }

    ensure_ai_inbox_columns(conn)
    dlg_row = conn.execute("SELECT * FROM dialogs WHERE id = ?", (did,)).fetchone()
    if dlg_row is None:
        return {
            "ok": False,
            "error": "dialog_not_found",
            "dialog_id": did,
            "intent": intent,
            "confidence": confidence,
            "is_hot": is_hot,
            "ooo_return_date": ooo_return_date,
            "dnc_marked": False,
            "stopped_recipients": 0,
            "snooze_until": None,
            "waiting_videos_marked": False,
            "lead_ids": [],
        }

    dlg = as_dict(dlg_row)
    conn.execute(
        """
        UPDATE dialogs
        SET ai_intent = ?,
            ai_intent_confidence = ?,
            ai_intent_updated_at = ?,
            ooo_return_date = ?
        WHERE id = ?
        """,
        (
            intent,
            confidence,
            now,
            ooo_return_date if intent == "later_ooo" else None,
            did,
        ),
    )

    lead_ids = _resolve_dialog_lead_ids(conn, dlg)
    dnc_marked = False
    stopped_recipients = 0
    snooze_until_set: str | None = None
    waiting_videos_marked = False

    if intent == "not_interested":
        # Auto-stop all active outreach recipients (pending / in_progress) for this lead/peer
        if _table_exists(conn, "campaign_recipients"):
            rc_clauses: list[str] = []
            rc_params: list[Any] = []
            if lead_ids:
                ph = ",".join("?" for _ in lead_ids)
                rc_clauses.append(f"lead_id IN ({ph})")
                rc_params.extend(lead_ids)
            if dlg.get("peer_id") is not None:
                rc_clauses.append("telegram_user_id = ?")
                rc_params.append(int(dlg["peer_id"]))
            uname = clean_tg_username_lookup(dlg.get("username"))
            if uname:
                rc_clauses.append(
                    f"(username IS NOT NULL AND {sql_norm_tg_username_expr('username')} = ?)"
                )
                rc_params.append(uname)
            phone_digits = re.sub(r"\D", "", str(dlg.get("phone") or ""))
            if len(phone_digits) >= 7:
                sql_phone_expr = (
                    "substr(replace(replace(replace(replace(replace(phone, '+', ''), ' ', ''), '-', ''), '(', ''), ')', ''), -15)"
                )
                rc_clauses.append(f"(phone IS NOT NULL AND {sql_phone_expr} = ?)")
                rc_params.append(phone_digits[-15:])

            if rc_clauses:
                cur = conn.execute(
                    f"""
                    UPDATE campaign_recipients
                    SET status = 'failed',
                        error_text = 'dnc_not_interested',
                        updated_at = ?
                    WHERE status IN ('pending', 'in_progress')
                      AND ({' OR '.join(rc_clauses)})
                    """,
                    [now, *rc_params],
                )
                stopped_recipients = int(cur.rowcount or 0)

        # Mark DNC on matched leads (never touch closed-won status)
        if lead_ids and _table_exists(conn, "leads"):
            for lid in lead_ids:
                lrow = conn.execute(
                    "SELECT id, status, airtable_status FROM leads WHERE id = ?",
                    (lid,),
                ).fetchone()
                if lrow is None:
                    continue
                if is_closed_lead_status(lrow["status"], lrow["airtable_status"], won_only=True) or (
                    str(lrow["status"] or "").strip().lower() in UNQUALIFIED_STATUS_ALIASES
                    or str(lrow["airtable_status"] or "").strip().lower() in UNQUALIFIED_STATUS_ALIASES
                ):
                    conn.execute(
                        "UPDATE leads SET do_not_contact = 1, snooze_until = NULL, updated_at = ? WHERE id = ?",
                        (now, lid),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE leads
                        SET do_not_contact = 1,
                            status = 'lost',
                            snooze_until = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, lid),
                    )
                dnc_marked = True
                _record_event_quiet(
                    conn,
                    lid,
                    "auto_dnc",
                    "Авто-DNC: клиент отказался (not_interested)",
                    {
                        "dialog_id": did,
                        "intent": intent,
                        "confidence": confidence,
                        "stopped_recipients": stopped_recipients,
                    },
                    now,
                )

    elif intent == "later_ooo" and ooo_return_date:
        try:
            ret_date = date.fromisoformat(ooo_return_date)
            snooze_dt = datetime(
                ret_date.year, ret_date.month, ret_date.day, 9, 0, 0, tzinfo=timezone.utc
            ) + timedelta(days=1)
            snooze_until_set = snooze_dt.isoformat()
        except ValueError:
            snooze_until_set = None

        if snooze_until_set and lead_ids and _table_exists(conn, "leads"):
            for lid in lead_ids:
                lrow = conn.execute(
                    "SELECT status, airtable_status FROM leads WHERE id = ?",
                    (lid,),
                ).fetchone()
                if lrow is not None and is_closed_lead_status(lrow["status"], lrow["airtable_status"]):
                    continue
                conn.execute(
                    """
                    UPDATE leads
                    SET snooze_until = ?,
                        snooze_cancel_on_reply = 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (snooze_until_set, now, lid),
                )
                _record_event_quiet(
                    conn,
                    lid,
                    "auto_ooo_snooze",
                    f"Авто-Snooze OOO до {snooze_until_set[:10]}",
                    {
                        "dialog_id": did,
                        "ooo_return_date": ooo_return_date,
                        "snooze_until": snooze_until_set,
                    },
                    now,
                )

    elif intent == "demo_request" and lead_ids and _table_exists(conn, "leads"):
        for lid in lead_ids:
            lrow = conn.execute(
                "SELECT id, status, airtable_status, video_status FROM leads WHERE id = ?",
                (lid,),
            ).fetchone()
            if lrow is None:
                continue
            if is_closed_lead_status(lrow["status"], lrow["airtable_status"]):
                continue
            cur_vs = str(lrow["video_status"] or "none").strip().lower()
            if cur_vs not in ("", "none"):
                continue
            conn.execute(
                "UPDATE leads SET video_status = 'waiting_videos', updated_at = ? WHERE id = ?",
                (now, lid),
            )
            waiting_videos_marked = True
            _record_event_quiet(
                conn,
                lid,
                "auto_waiting_videos",
                "Авто-очередь: клиент запросил видео/примеры (demo_request)",
                {
                    "dialog_id": did,
                    "intent": intent,
                    "confidence": confidence,
                },
                now,
            )

    if commit:
        conn.commit()

    return {
        "ok": True,
        "dialog_id": did,
        "intent": intent,
        "confidence": confidence,
        "is_hot": is_hot,
        "ooo_return_date": ooo_return_date if intent == "later_ooo" else None,
        "dnc_marked": dnc_marked,
        "stopped_recipients": stopped_recipients,
        "snooze_until": snooze_until_set,
        "waiting_videos_marked": waiting_videos_marked,
        "lead_ids": lead_ids,
    }


def backfill_waiting_videos_from_inbox(
    conn: sqlite3.Connection,
    *,
    commit: bool = True,
) -> dict[str, int]:
    """Scan open inbound dialogs whose lead has no video_status and mark demo requests as waiting_videos."""
    if _is_readonly_sqlite(conn) or not _table_exists(conn, "dialogs") or not _table_exists(conn, "leads"):
        return {"scanned": 0, "marked": 0}
    ensure_ai_inbox_columns(conn)
    has_archived = "archived" in {r[1] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()}
    archived_clause = "AND COALESCE(d.archived, 0) = 0" if has_archived else ""
    rows = conn.execute(
        f"""
        SELECT d.id, d.last_message_preview, l.status AS lead_status, l.airtable_status AS lead_airtable_status
        FROM dialogs d
        JOIN leads l ON l.id = d.lead_id
        WHERE d.peer_type = 'user'
          AND COALESCE(d.is_group, 0) = 0
          {archived_clause}
          AND COALESCE(d.last_from_peer, 0) = 1
          AND COALESCE(NULLIF(TRIM(l.video_status), ''), 'none') = 'none'
        ORDER BY COALESCE(d.last_message_at, '') DESC, d.id DESC
        """
    ).fetchall()
    has_messages = _table_exists(conn, "messages")
    scanned = 0
    marked = 0
    for row in rows:
        if is_closed_lead_status(row["lead_status"], row["lead_airtable_status"]):
            continue
        scanned += 1
        did = int(row["id"])
        text = ""
        if has_messages:
            m_row = conn.execute(
                """
                SELECT text, transcript_text
                FROM messages
                WHERE dialog_id = ? AND direction = 'in'
                  AND COALESCE(deleted_at, '') = ''
                ORDER BY id DESC
                LIMIT 1
                """,
                (did,),
            ).fetchone()
            if m_row is not None:
                text = str(m_row["text"] or m_row["transcript_text"] or "").strip()
        if not text:
            text = str(row["last_message_preview"] or "").strip()
        if not text:
            continue
        res = classify_incoming_intent(text)
        if res.get("intent") != "demo_request":
            continue
        side = apply_intent_side_effects(conn, did, res, commit=False)
        if side.get("waiting_videos_marked"):
            marked += 1
    if commit and conn.in_transaction:
        conn.commit()
    return {"scanned": scanned, "marked": marked}


def maybe_auto_transcribe_message(
    conn: sqlite3.Connection,
    dialog_id: int,
    message_id: int,
    media_bytes: bytes | None = None,
    *,
    filename: str = "voice.ogg",
    transcribe_fn=None,
) -> dict[str, Any]:
    """Auto-transcribe incoming voice/video_note via Groq/OpenAI Whisper and re-run intent triage."""
    did = int(dialog_id)
    mid = int(message_id)
    ensure_ai_inbox_columns(conn)

    msg_row = conn.execute(
        "SELECT * FROM messages WHERE dialog_id = ? AND id = ? LIMIT 1",
        (did, mid),
    ).fetchone()
    if msg_row is None:
        msg_row = conn.execute(
            "SELECT * FROM messages WHERE dialog_id = ? AND telegram_message_id = ? LIMIT 1",
            (did, mid),
        ).fetchone()
    if msg_row is None:
        return {
            "ok": False,
            "status": "not_found",
            "dialog_id": did,
            "message_id": mid,
            "transcript_text": None,
            "transcript_status": "not_found",
            "transcript_engine": None,
            "intent_result": None,
            "side_effects": None,
        }

    msg = as_dict(msg_row)
    db_msg_id = int(msg["id"])
    existing_txt = str(msg.get("transcript_text") or "").strip()
    existing_st = str(msg.get("transcript_status") or "").strip().lower()
    if existing_txt and existing_st in ("done", "ready"):
        intent_res = classify_incoming_intent(existing_txt)
        return {
            "ok": True,
            "status": existing_st,
            "cached": True,
            "dialog_id": did,
            "message_id": db_msg_id,
            "transcript_text": existing_txt,
            "transcript_status": existing_st,
            "transcript_engine": msg.get("transcript_engine"),
            "intent_result": intent_res,
            "side_effects": None,
        }

    payload = bytes(media_bytes) if media_bytes else b""
    effective_filename = str(msg.get("media_filename") or filename or "voice.ogg").strip() or "voice.ogg"

    if not payload:
        local_path: Path | None = None
        media_url = str(msg.get("media_url") or "").strip()
        if media_url.startswith("/media/inbox/"):
            cand = INBOX_MEDIA_DIR / Path(media_url).name
            if cand.is_file() and cand.stat().st_size > 0:
                local_path = cand
        if local_path is None:
            tg_mid = msg.get("telegram_message_id") or db_msg_id
            for ext in (".ogg", ".mp4", ".wav", ".mp3", ".webm"):
                cand = INBOX_MEDIA_DIR / f"dlg{did}_msg{int(tg_mid)}{ext}"
                if cand.is_file() and cand.stat().st_size > 0:
                    local_path = cand
                    break
        if local_path is not None:
            try:
                payload = local_path.read_bytes()
                if not msg.get("media_filename"):
                    effective_filename = local_path.name
            except OSError:
                payload = b""

    if not payload:
        return {
            "ok": False,
            "status": "no_media",
            "dialog_id": did,
            "message_id": db_msg_id,
            "transcript_text": None,
            "transcript_status": "no_media",
            "transcript_engine": None,
            "intent_result": None,
            "side_effects": None,
        }

    if transcribe_fn is None:
        groq_key = (os.environ.get("GROQ_API_KEY") or "").strip()
        openai_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
        if not groq_key and not openai_key:
            return {
                "ok": False,
                "status": "unavailable",
                "dialog_id": did,
                "message_id": db_msg_id,
                "transcript_text": None,
                "transcript_status": "unavailable",
                "transcript_engine": None,
                "intent_result": None,
                "side_effects": None,
            }
        from app.media_pipeline import transcribe_media_whisper

        stt = transcribe_media_whisper(payload, filename=effective_filename)
    else:
        try:
            stt = transcribe_fn(payload, filename=effective_filename)
        except TypeError:
            stt = transcribe_fn(payload)
        except Exception as exc:
            stt = {"status": "error", "text": None, "engine": None, "error": str(exc)}

    if not isinstance(stt, dict):
        stt = {"status": "error", "text": None, "engine": None}

    status = str(stt.get("status") or "error").strip().lower()
    text = str(stt.get("text") or "").strip() or None
    engine = str(stt.get("engine") or "").strip() or None
    now = utc_now()

    if not _is_readonly_sqlite(conn):
        conn.execute(
            """
            UPDATE messages
            SET transcript_text = COALESCE(?, transcript_text),
                transcript_status = ?,
                transcript_engine = COALESCE(?, transcript_engine),
                updated_at = ?
            WHERE id = ?
            """,
            (text, status, engine, now, db_msg_id),
        )
        conn.commit()

    intent_result: dict[str, Any] | None = None
    side_effects: dict[str, Any] | None = None
    if status in ("done", "ready") and text:
        intent_result = classify_incoming_intent(text)
        # Gate C: only apply inbound triage side effects for incoming messages
        if str(msg.get("direction") or "").strip().lower() == "in" and not _is_readonly_sqlite(conn):
            side_effects = apply_intent_side_effects(conn, did, intent_result, now_iso=now)

    return {
        "ok": status in ("done", "ready"),
        "status": status,
        "dialog_id": did,
        "message_id": db_msg_id,
        "transcript_text": text,
        "transcript_status": status,
        "transcript_engine": engine,
        "intent_result": intent_result,
        "side_effects": side_effects,
        "error": stt.get("error"),
    }


def has_needy_language(text: str) -> list[str]:
    """Return list of matched @Dre_Ghost_ Anti-Needy banned phrases found in text."""
    raw = str(text or "")
    hits: list[str] = []
    for phrase, pattern in _ANTI_NEEDY_REGEXES:
        if pattern.search(raw):
            hits.append(phrase)
    return hits


def load_softugc_cases_bank(*, cases_path: Path | None = None) -> list[str]:
    """Load public SoftUGC proof bullets from cases_bank, stripping internal cost/pricing sections."""
    fallback = [
        "gutz156 (faceless AI UGC, US): 183.5M views in 90 days, 241K followers from 0, 94.8% cold reach.",
        "kurilozakutilo (turnkey AI UGC pipeline): 90 videos/month, reach x2, views x3, 0 hours of founder filming.",
    ]
    path = cases_path or (ROOT / "leadgen" / "job_cases_bank.md")
    if not path.is_file():
        return fallback
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return fallback

    bullets: list[str] = []
    in_cases_section = False
    skip_section = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            low_h = stripped.lower()
            skip_section = any(
                k in low_h for k in ("прайс", "чего не палить", "внутренн", "ссылки")
            )
            in_cases_section = any(k in low_h for k in ("кейсы", "аргумент"))
            continue
        if skip_section or not in_cases_section or not stripped:
            continue
        low_l = stripped.lower()
        if any(tok in low_l for tok in ("внутреннее", "себестоимость", "600 ₽", "0,5$", "0.5$", "instories")):
            continue
        if _LEGACY_CREATOROS_RE.search(stripped):
            continue
        if stripped.startswith("### ") or stripped.startswith("- "):
            bullets.append(stripped.lstrip("#- ").strip())
            if len(bullets) >= 8:
                break
    return bullets or fallback


@lru_cache(maxsize=1)
def _load_default_softugc_qa_dataset() -> tuple[dict[str, Any], ...]:
    path = Path(__file__).resolve().parent / "softugc_qa_dataset.json"
    if not path.is_file():
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ()
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if isinstance(item, dict) and item.get("id"))


def load_softugc_qa_dataset(*, dataset_path: Path | None = None) -> list[dict[str, Any]]:
    """Load the structured SoftUGC v3 real-client Q&A playbook dataset."""
    if dataset_path is None:
        return [dict(item) for item in _load_default_softugc_qa_dataset()]
    if not dataset_path.is_file():
        return []
    try:
        raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict) and item.get("id")]


def _first_sentence(text: str, *, max_len: int = 120) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return ""
    head = clean.split(". ", 1)[0].strip()
    if not head:
        head = clean
    if len(head) > max_len:
        return head[: max_len - 3].rstrip() + "..."
    return head


def select_relevant_qa_examples(
    intent: str,
    last_in_text: str,
    lang: str,
    limit: int = 3,
    *,
    dataset_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Pick top Q&A entries matching intent + incoming client question keywords."""
    entries = load_softugc_qa_dataset(dataset_path=dataset_path)
    if not entries:
        return []

    clean_lang = "ru" if str(lang or "").strip().lower().startswith("ru") else "en"
    clean_intent = str(intent or "").strip().lower()
    text_low = str(last_in_text or "").strip().lower()

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, entry in enumerate(entries):
        score = 0
        tags = [str(t).strip().lower() for t in (entry.get("intent_tags") or [])]
        if clean_intent and clean_intent in tags:
            score += 5
        for kw in entry.get("trigger_keywords") or []:
            kw_low = str(kw or "").strip().lower()
            if kw_low and kw_low in text_low:
                score += 2
        scored.append((score, idx, entry))

    max_score = max((s for s, _idx, _e in scored), default=0)
    if max_score <= 0:
        fallback_order = {
            "positive_book_call": 0,
            "pricing_anchor": 1,
            "how_it_works_infra": 2,
        }
        chosen = sorted(
            entries,
            key=lambda e: (fallback_order.get(str(e.get("id") or ""), 99), entries.index(e)),
        )[: max(1, int(limit))]
    else:
        chosen = [
            entry
            for _s, _idx, entry in sorted(scored, key=lambda item: (-item[0], item[1]))
        ][: max(1, int(limit))]

    resolved: list[dict[str, Any]] = []
    for entry in chosen:
        lang_block = entry.get(clean_lang) or entry.get("en") or entry.get("ru") or {}
        if not isinstance(lang_block, dict):
            lang_block = {}
        resolved.append(
            {
                "id": str(entry.get("id") or ""),
                "category": str(entry.get("category") or ""),
                "links_to": [str(x) for x in (entry.get("links_to") or []) if str(x).strip()],
                "real_client_question": str(lang_block.get("real_client_question") or "").strip(),
                "winning_reply": str(lang_block.get("winning_reply") or "").strip(),
                "anti_example": str(lang_block.get("anti_example") or "").strip(),
                "why_logic": str(lang_block.get("why_logic") or "").strip(),
            }
        )
    return resolved


def _detect_reply_language(messages: list[dict[str, Any]], lead_meta: dict[str, Any]) -> str:
    # Prefer the language of the latest incoming messages/transcripts
    for m in reversed(messages):
        if str(m.get("direction") or "").lower() != "in":
            continue
        body = " ".join(
            part for part in (str(m.get("text") or ""), str(m.get("transcript_text") or "")) if part.strip()
        )
        if not body:
            continue
        if _CYRILLIC_RE.search(body):
            return "ru"
        if re.search(r"[A-Za-z]{3,}", body):
            return "en"
    lang = str(lead_meta.get("language") or "").strip().lower()
    if lang.startswith("ru"):
        return "ru"
    return "en"


def _build_deterministic_draft(
    *,
    mode: str,
    intent: str,
    lang: str,
    lead_name: str,
    company: str,
    niche: str,
    last_in_text: str,
    matched_qa: list[dict[str, Any]] | None = None,
) -> str:
    first_name = lead_name.split()[0] if lead_name else ""
    greeting_en = f"Hey {first_name}, " if first_name else ""
    greeting_ru = f"{first_name}, " if first_name else ""
    target_en = company or niche or "your brand"
    target_ru = company or niche or "ваш проект"
    has_specific_target = bool(company or niche)

    if mode == "the_go":
        if lang == "ru":
            return (
                f"{greeting_ru}проще за 15 минут показать, как конвейер SoftUGC закрывает "
                f"поток Tier-1 органики и AI UGC-креативов для {target_ru} (кейсы XPLabs 8M просмотров и Animus 700K). "
                "Четверг или пятница на 15 минут, что удобнее?"
            )
        return (
            f"{greeting_en}easiest way is to walk through how our SoftUGC AI UGC pipeline would plug into {target_en} "
            "(similar to XPLabs 8M views / 9,800 installs and Animus 700K views / 36 buyers). "
            "Thu or Fri for a quick 15?"
        )

    if mode == "price_deflect":
        if lang == "ru":
            return (
                f"{greeting_ru}вилка по SoftUGC зависит от объёма просмотров, форматов и целевого ГЕО "
                f"для {target_ru}. Чтобы не гадать с цифрами в чате, давайте на 15 минут в чт или пт, "
                "покажем живой дашборд и сразу дадим точный расчёт?"
            )
        return (
            f"{greeting_en}pricing in SoftUGC depends on monthly view volume, creative formats, and target geo "
            f"for {target_en}. Easier to scope accurately live than guess in DM - Thu or Fri for a quick 15?"
        )

    if mode == "calm_bump":
        if lang == "ru":
            return (
                f"{greeting_ru}если AI UGC и органика для {target_ru} сейчас не в фокусе, спокойно закрою ветку, "
                "без проблем. Если задача актуальна, можем за 15 минут разобрать формат SoftUGC в чт или пт."
            )
        return (
            f"{greeting_en}if scaling AI UGC for {target_en} is not a focus right now, I will close the loop here. "
            "If it is still on your radar, happy to walk through SoftUGC - Thu or Fri for a quick 15?"
        )

    # mode == "draft" (Q&A playbook grounded response)
    top_qa = matched_qa[0] if matched_qa else None
    if top_qa and top_qa.get("winning_reply"):
        base_reply = str(top_qa["winning_reply"]).strip()
        if intent == "not_interested":
            return base_reply
        prefix = ""
        if lang == "ru":
            if has_specific_target and target_ru.lower() not in base_reply.lower():
                prefix = f"{greeting_ru}для {target_ru}: "
            elif greeting_ru:
                prefix = greeting_ru
        else:
            if has_specific_target and target_en.lower() not in base_reply.lower():
                prefix = f"{greeting_en}for {target_en}: "
            elif greeting_en:
                prefix = greeting_en
        combined = f"{prefix}{base_reply}".strip()
        if "softugc" not in combined.lower():
            combined = f"SoftUGC: {combined}"
        return combined

    if intent == "pricing_question":
        return _build_deterministic_draft(
            mode="price_deflect",
            intent=intent,
            lang=lang,
            lead_name=lead_name,
            company=company,
            niche=niche,
            last_in_text=last_in_text,
            matched_qa=matched_qa,
        )

    if intent == "demo_request":
        if lang == "ru":
            return (
                f"{greeting_ru}понял, по SoftUGC можем показать релевантные примеры AI UGC под {target_ru} "
                "(XPLabs 8M просмотров / 9,800 установок, Animus 700K просмотров / 36 продаж). "
                "Какой формат сейчас в приоритете: короткие хуки под перформанс или нативные обзоры?"
            )
        return (
            f"{greeting_en}got it, happy to share relevant SoftUGC AI UGC examples tailored to {target_en} "
            "(XPLabs 8M views / 9,800 installs and Animus 700K views / 36 buyers). "
            "Are you mainly focused on paid performance hooks or organic Reels/TikTok right now?"
        )

    if intent == "objection":
        if lang == "ru":
            return (
                f"{greeting_ru}понимаю скепсис, большинство AI-роликов действительно выглядят шаблонно. "
                f"В SoftUGC мы делаем консистентных персон и нативные ролики с нуля под {target_ru} "
                "(XPLabs 8M просмотров, Animus 700K). Можем за 15 минут показать живые примеры в чт или пт?"
            )
        return (
            f"{greeting_en}fair point, most generic AI ads look uncanny. "
            f"With SoftUGC we build consistent product-in-hand creators and native reels for {target_en} "
            "(XPLabs 8M views / Animus 700K). Worth a quick look on Thu or Fri for a quick 15?"
        )

    if lang == "ru":
        return (
            f"{greeting_ru}отлично, спасибо за ответ! В SoftUGC мы собираем системный AI UGC-конвейер "
            f"под {target_ru} с оплатой за гарантированные Tier-1 просмотры (XPLabs 8M, Animus 700K). "
            "Чт или пт на 15 минут, чтобы разобрать ваш формат?"
        )
    return (
        f"{greeting_en}makes sense. At SoftUGC we build repeatable AI UGC pipelines for teams like {target_en} "
        "where you pay strictly for guaranteed Tier-1 views (XPLabs 8M, Animus 700K). "
        "Thu or Fri for a quick 15?"
    )


def _sanitize_reply_draft(
    raw_draft: str,
    *,
    mode: str,
    intent: str,
    lang: str,
    fallback_draft: str,
) -> tuple[str, list[str]]:
    warnings: list[str] = []
    text = str(raw_draft or "").strip()
    if not text:
        warnings.append("empty_llm_fallback")
        return fallback_draft, warnings

    # 1. Sacred Rule 1: scrub any legacy brand token -> SoftUGC
    if _LEGACY_CREATOROS_RE.search(text):
        text = _LEGACY_CREATOROS_RE.sub("SoftUGC", text)
        warnings.append("scrubbed_legacy_brand")

    # 2. Anti-Needy Guardrail (@Dre_Ghost_)
    needy_hits = has_needy_language(text)
    if needy_hits:
        for phrase in needy_hits:
            warnings.append(f"removed_needy_phrase:{phrase}")
            text = re.sub(re.escape(phrase) + r"[\s,!:;-]*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s{2,}", " ", text).strip(" ,.-—")
        if len(text) < 20 or has_needy_language(text):
            text = fallback_draft
            warnings.append("replaced_with_anti_needy_fallback")

    # 3. Never dump full pricing / internal cost in DM
    if (mode in ("price_deflect", "draft") or intent == "pricing_question") and _PRICE_DUMP_RE.search(text):
        text = fallback_draft
        warnings.append("scrubbed_price_dump")

    text = re.sub(r"\s+—\s+", ", ", text)
    text = re.sub(r"—\s+", ", ", text)
    text = re.sub(r"\s+—(?=$|[.!?])", "", text)
    text = text.replace("—", "-")
    text = re.sub(r"\s{2,}", " ", text).strip()

    # 4. Enforce assumptive call close in the_go
    if mode == "the_go":
        has_assumptive = bool(
            re.search(
                r"(?:thu\s+or\s+fri|thursday\s+or\s+friday|quick\s+15|15\s*min|четверг\s+или\s+пятниц|чт\s+или\s+пт|15\s+минут)",
                text,
                re.IGNORECASE,
            )
        )
        if not has_assumptive:
            closer = (
                " Четверг или пятница на 15 минут, что удобнее?"
                if lang == "ru"
                else " Thu or Fri for a quick 15?"
            )
            body = text.rstrip()
            if body and body[-1] not in ".!?":
                body += "."
            text = body + closer
            warnings.append("appended_assumptive_the_go")

    return text.strip(), warnings


def is_ai_copilot_llm_enabled() -> bool:
    """Return True when live RelayFast draft generation is enabled for Inbox Copilot."""
    raw = os.environ.get("CRMTG_AI_COPILOT_LLM", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def call_copilot_relayfast(
    prompt: str,
    *,
    timeout: int = 7,
    deadline_cap: float = 26.0,
) -> dict[str, str]:
    """Call RelayFast (claude-sonnet-5 with fallback ladder) for a single Inbox Copilot draft."""
    from leadgen.relay_route import chat_with_model, has_llm_api_key

    if not has_llm_api_key():
        return {}
    preferred_model = os.environ.get("CRMTG_AI_COPILOT_MODEL", "").strip() or None
    content, model_used = chat_with_model(
        [
            {
                "role": "system",
                "content": (
                    "You are a senior SoftUGC B2B sales setter. "
                    "Reply concisely with ONLY the DM message text."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        max_tokens=1600,
        temperature=0.4,
        timeout=timeout,
        preferred_model=preferred_model,
        deadline_cap=max(float(deadline_cap), float(timeout) + 4.0),
    )
    return {"draft": str(content or "").strip(), "model": str(model_used or "")}


def _prepare_grounded_reply_draft(
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    mode: str = "draft",
) -> dict[str, Any]:
    clean_mode = str(mode or "draft").strip().lower()
    if clean_mode not in VALID_DRAFT_MODES:
        raise ValueError(f"Unsupported draft mode: {mode!r}")

    did = int(dialog_id)
    dlg_row = conn.execute("SELECT * FROM dialogs WHERE id = ?", (did,)).fetchone()
    if dlg_row is None:
        raise LookupError("dialog")
    dlg = as_dict(dlg_row)

    lead_meta: dict[str, Any] = {}
    lead_ids = _resolve_dialog_lead_ids(conn, dlg)
    if lead_ids and _table_exists(conn, "leads"):
        lrow = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_ids[0],)).fetchone()
        if lrow is not None:
            lead_meta = as_dict(lrow)

    lead_name = str(lead_meta.get("name") or dlg.get("title") or "").strip()
    company = str(lead_meta.get("company") or "").strip()
    niche = str(lead_meta.get("niche") or "").strip()
    website = str(lead_meta.get("url") or lead_meta.get("company_domain") or "").strip()
    lead_source = str(lead_meta.get("lead_source") or "").strip()

    recent_messages: list[dict[str, Any]] = []
    if _table_exists(conn, "messages"):
        msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
        has_transcript = "transcript_text" in msg_cols
        has_deleted = "deleted_at" in msg_cols
        sel_cols = "id, direction, text, media_type, sent_at"
        if has_transcript:
            sel_cols += ", transcript_text"
        where_deleted = "AND deleted_at IS NULL" if has_deleted else ""
        rows = conn.execute(
            f"""
            SELECT {sel_cols}
            FROM messages
            WHERE dialog_id = ? {where_deleted}
            ORDER BY id DESC
            LIMIT 10
            """,
            (did,),
        ).fetchall()
        recent_messages = [as_dict(r) for r in reversed(rows)]

    convo_lines: list[str] = []
    last_in_text = ""
    for m in recent_messages:
        role = "Client" if str(m.get("direction") or "").lower() == "in" else "SoftUGC"
        body_parts: list[str] = []
        if str(m.get("text") or "").strip():
            body_parts.append(str(m["text"]).strip())
        if str(m.get("transcript_text") or "").strip():
            body_parts.append(f"[Voice transcript]: {str(m['transcript_text']).strip()}")
        if not body_parts and m.get("media_type"):
            body_parts.append(f"[{m['media_type']}]")
        line_body = " ".join(body_parts).strip()
        if line_body:
            convo_lines.append(f"{role}: {line_body}")
            if role == "Client":
                last_in_text = line_body

    if not last_in_text and dlg.get("last_message_preview"):
        last_in_text = str(dlg["last_message_preview"]).strip()

    stored_intent = str(dlg.get("ai_intent") or "").strip().lower()
    if stored_intent in VALID_INTENTS:
        intent = stored_intent
    elif last_in_text:
        intent = str(classify_incoming_intent(last_in_text).get("intent") or "noise")
    else:
        intent = "noise"

    lang = _detect_reply_language(recent_messages, lead_meta)
    cases_bullets = load_softugc_cases_bank()
    matched_qa = select_relevant_qa_examples(intent, last_in_text, lang, limit=3)
    matched_qa_ids = [str(item.get("id") or "") for item in matched_qa if item.get("id")]
    why_short = _first_sentence(
        matched_qa[0].get("why_logic", "") if matched_qa else "",
        max_len=120,
    )

    fallback_draft = _build_deterministic_draft(
        mode=clean_mode,
        intent=intent,
        lang=lang,
        lead_name=lead_name,
        company=company,
        niche=niche,
        last_in_text=last_in_text,
        matched_qa=matched_qa,
    )
    qa_blocks: list[str] = []
    for qa in matched_qa:
        links_str = ", ".join(qa.get("links_to") or []) or "book_call"
        qa_blocks.append(
            f"[{qa['id']}] Client Q: {qa['real_client_question']}\n"
            f"  Winning SoftUGC Reply: {qa['winning_reply']}\n"
            f"  WHY it works (causal logic): {qa['why_logic']}\n"
            f"  Next step link: {links_str}\n"
            f"  AVOID (what lost real deals): {qa['anti_example']}"
        )
    qa_section = (
        "- Real-Client Q&A Playbook Matches (mirror this exact style, causal logic, and next-step links):\n"
        + "\n".join(qa_blocks)
        + "\n"
        if qa_blocks
        else ""
    )

    prompt = (
        "You are a senior SoftUGC B2B setter drafting ONE short DM reply for human approval.\n"
        "STRICT RULES:\n"
        "- Brand is strictly SoftUGC. Geo wording strictly Tier-1. NEVER offer 3 free custom demos or revshare/CPA.\n"
        "- SoftUGC v3 facts: $2-$3 CPM, paid pilot 500K views / $1,500, Growth 2M views / $5,000, "
        "cases XPLabs (8M views, 9,800 installs) & Animus (700K views, 36 buyers), "
        "casestudies https://softugc.com/casestudies, cal https://cal.com/timorlenok/softugc.\n"
        "- Zero em-dashes and zero double hyphens (--). In Russian, always use formal 'вы'.\n"
        "- Follow @Dre_Ghost_ Anti-Needy & Sell-the-Call rules: NEVER use 'just checking in', "
        "'would love to', 'no worries if not', or apologetic filler.\n"
        "- In mode='price_deflect', never state dollar figures; sell a quick 15-min call.\n"
        "- For mode='the_go', close assumptively with 'Thu or Fri for a quick 15?' (or Russian equivalent).\n"
        f"- Language: {lang.upper()}\n"
        f"- Mode: {clean_mode} | Detected Intent: {intent}\n"
        f"- Lead Profile: name={lead_name or 'N/A'}, company={company or 'N/A'}, "
        f"niche={niche or 'N/A'}, website={website or 'N/A'}, source={lead_source or 'N/A'}\n"
        "- SoftUGC Verified Cases:\n  - " + "\n  - ".join(cases_bullets[:4]) + "\n"
        + qa_section
        + "- Last 10 Messages (including voice transcripts):\n"
        + ("\n".join(convo_lines) if convo_lines else "(no prior messages)")
        + "\n\nReturn ONLY the reply text."
    )
    return {
        "mode": clean_mode,
        "intent": intent,
        "lang": lang,
        "fallback_draft": fallback_draft,
        "prompt": prompt,
        "matched_qa_ids": matched_qa_ids,
        "why_short": why_short,
    }


def _finalize_grounded_reply_draft(
    ctx: dict[str, Any],
    *,
    llm_out: Any = None,
    llm_model: str | None = None,
    llm_attempted: bool = False,
    llm_error: BaseException | None = None,
) -> dict[str, Any]:
    warnings: list[str] = []
    candidate_draft = ctx["fallback_draft"]
    used_llm = False
    model_used: str | None = None

    if llm_error is not None:
        warnings.append(f"llm_error:{type(llm_error).__name__}")
    elif llm_attempted:
        extracted = llm_out
        if isinstance(llm_out, dict):
            extracted = llm_out.get("draft") or llm_out.get("text") or ""
            llm_model = str(llm_out.get("model") or llm_model or "").strip() or None
        llm_str = str(extracted or "").strip()
        if llm_str:
            candidate_draft = llm_str
            used_llm = True
            model_used = str(llm_model).strip() if llm_model else None
        else:
            warnings.append("empty_llm_response")

    final_draft, san_warnings = _sanitize_reply_draft(
        candidate_draft,
        mode=ctx["mode"],
        intent=ctx["intent"],
        lang=ctx["lang"],
        fallback_draft=ctx["fallback_draft"],
    )
    warnings.extend(san_warnings)
    return {
        "draft": final_draft,
        "mode": ctx["mode"],
        "intent": ctx["intent"],
        "lang": ctx["lang"],
        "matched_qa_ids": list(ctx.get("matched_qa_ids") or []),
        "why_short": str(ctx.get("why_short") or ""),
        "used_llm": used_llm,
        "model": model_used if used_llm else None,
        "warnings": warnings,
    }


def generate_grounded_reply_draft(
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    mode: str = "draft",
    llm_fn=None,
) -> dict[str, Any]:
    """Generate a Human-in-the-Loop grounded SoftUGC reply draft. NEVER sends."""
    ctx = _prepare_grounded_reply_draft(conn, dialog_id, mode=mode)
    llm_out = None
    llm_error: BaseException | None = None
    if llm_fn is not None:
        try:
            llm_out = llm_fn(ctx["prompt"])
        except Exception as exc:
            logger.debug("generate_grounded_reply_draft llm_fn fallback: %s", exc)
            llm_error = exc
    return _finalize_grounded_reply_draft(
        ctx,
        llm_out=llm_out,
        llm_attempted=llm_fn is not None,
        llm_error=llm_error,
    )


async def generate_grounded_reply_draft_async(
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    mode: str = "draft",
    llm_fn=None,
) -> dict[str, Any]:
    """Async RelayFast-backed Inbox Copilot draft generator with safe template fallback."""
    with locked_conn(conn):
        ctx = _prepare_grounded_reply_draft(conn, dialog_id, mode=mode)

    active_llm = llm_fn
    if active_llm is None and is_ai_copilot_llm_enabled():
        from leadgen.relay_route import has_llm_api_key

        if has_llm_api_key():
            active_llm = call_copilot_relayfast

    llm_out = None
    llm_error: BaseException | None = None
    if active_llm is not None:
        try:
            llm_out = await asyncio.to_thread(active_llm, ctx["prompt"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("generate_grounded_reply_draft_async llm fallback: %s", exc)
            llm_error = exc

    return _finalize_grounded_reply_draft(
        ctx,
        llm_out=llm_out,
        llm_attempted=active_llm is not None,
        llm_error=llm_error,
    )


def generate_dual_reply_drafts(
    conn: sqlite3.Connection,
    dialog_id: int,
    *,
    llm_fn=None,
    allow_llm: bool = True,
    timeout: int = 18,
) -> list[dict[str, Any]]:
    """Generate 2 distinct Q&A-grounded reply options (concurrently outside locked_conn)."""
    with locked_conn(conn):
        ctx_1 = _prepare_grounded_reply_draft(conn, dialog_id, mode="draft")
        mode_2 = (
            "calm_bump"
            if ctx_1["intent"] in ("later_ooo", "objection", "not_interested")
            else "the_go"
        )
        ctx_2 = _prepare_grounded_reply_draft(conn, dialog_id, mode=mode_2)

    active_llm = llm_fn
    if active_llm is None and allow_llm and is_ai_copilot_llm_enabled():
        from leadgen.relay_route import has_llm_api_key

        if has_llm_api_key():
            def _fast_llm(prompt_text: str) -> dict[str, str]:
                return call_copilot_relayfast(
                    prompt_text,
                    timeout=timeout,
                    deadline_cap=float(timeout) + 6.0,
                )

            active_llm = _fast_llm

    def _run_ctx(ctx_obj: dict[str, Any]) -> dict[str, Any]:
        llm_out = None
        llm_error: BaseException | None = None
        if active_llm is not None:
            try:
                llm_out = active_llm(ctx_obj["prompt"])
            except Exception as exc:
                logger.debug("generate_dual_reply_drafts llm fallback: %s", exc)
                llm_error = exc
        return _finalize_grounded_reply_draft(
            ctx_obj,
            llm_out=llm_out,
            llm_attempted=active_llm is not None,
            llm_error=llm_error,
        )

    if active_llm is not None:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_1 = pool.submit(_run_ctx, ctx_1)
            fut_2 = pool.submit(_run_ctx, ctx_2)
            res_1 = fut_1.result()
            res_2 = fut_2.result()
    else:
        res_1 = _run_ctx(ctx_1)
        res_2 = _run_ctx(ctx_2)
    norm_1 = " ".join(str(res_1.get("draft") or "").lower().split())
    norm_2 = " ".join(str(res_2.get("draft") or "").lower().split())
    if norm_2 == norm_1:
        alt_mode = "calm_bump" if mode_2 == "the_go" else "the_go"
        with locked_conn(conn):
            alt_ctx = _prepare_grounded_reply_draft(conn, dialog_id, mode=alt_mode)
        res_2 = _finalize_grounded_reply_draft(alt_ctx)
    return [res_1, res_2]


def compute_dialog_sla(
    *,
    ai_intent: str | None,
    last_from_peer: Any,
    last_message_at: str | None,
    lead_status: str | None = None,
    lead_airtable_status: str | None = None,
    is_group: Any = 0,
    is_bot: Any = 0,
    warn_min: int = 5,
    alert_min: int = 15,
    now_utc: datetime | str | None = None,
) -> tuple[str, float | None]:
    """Compute (sla_level, sla_wait_minutes) for a dialog row."""
    intent = str(ai_intent or "").strip().lower()
    if (
        intent not in HOT_INTENTS
        or int(last_from_peer or 0) != 1
        or int(is_group or 0) == 1
        or int(is_bot or 0) == 1
        or is_closed_lead_status(lead_status, lead_airtable_status)
    ):
        return "none", None

    last_dt = _parse_utc_dt(last_message_at)
    if last_dt is None:
        return "none", None

    now_dt = _parse_utc_dt(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    assert now_dt is not None
    wait_min = max(0.0, (now_dt - last_dt).total_seconds() / 60.0)
    rounded = round(wait_min, 1)
    if wait_min >= float(alert_min):
        return "breach_15m", rounded
    if wait_min >= float(warn_min):
        return "warn_5m", rounded
    return "none", rounded


def is_dialog_ghosting_rescue(
    *,
    ai_intent: str | None,
    had_hot_inbound: bool,
    last_from_peer: Any,
    last_message_at: str | None,
    lead_status: str | None = None,
    lead_airtable_status: str | None = None,
    is_group: Any = 0,
    is_bot: Any = 0,
    min_hours: float = 48.0,
    max_hours: float = 168.0,
    now_utc: datetime | str | None = None,
) -> bool:
    """True when dialog had inbound hot/positive reply, last msg out, silent 48h..168h, stage open."""
    if int(is_group or 0) == 1 or int(is_bot or 0) == 1:
        return False
    if int(last_from_peer or 0) != 0:
        return False

    intent = str(ai_intent or "").strip().lower()
    if intent == "not_interested":
        return False
    if not (had_hot_inbound or intent in HOT_INTENTS):
        return False

    st = str(lead_status or "").strip().lower()
    at = str(lead_airtable_status or "").strip().lower()
    if st in GHOSTING_EXCLUDED_STAGES or at in GHOSTING_EXCLUDED_STAGES:
        return False

    last_dt = _parse_utc_dt(last_message_at)
    if last_dt is None:
        return False
    now_dt = _parse_utc_dt(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    assert now_dt is not None
    silence_hours = (now_dt - last_dt).total_seconds() / 3600.0
    return float(min_hours) <= silence_hours <= float(max_hours)


def find_hot_sla_breaches(
    conn: sqlite3.Connection,
    *,
    warn_min: int = 5,
    alert_min: int = 15,
    now_utc: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Find unreplied hot dialogs silent >= warn_min, marking alert_due when >= alert_min & unalerted."""
    ensure_ai_inbox_columns(conn)
    if not _table_exists(conn, "dialogs"):
        return []

    dlg_cols = {r[1] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()}
    if "ai_intent" not in dlg_cols:
        return []

    now_dt = _parse_utc_dt(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    assert now_dt is not None

    has_sla_alerted = "sla_alerted_at" in dlg_cols
    has_is_bot = "is_bot" in dlg_cols
    has_leads = _table_exists(conn, "leads")

    sla_col = "d.sla_alerted_at" if has_sla_alerted else "NULL AS sla_alerted_at"
    bot_col = "COALESCE(d.is_bot, 0) AS is_bot" if has_is_bot else "0 AS is_bot"

    if has_leads:
        sql = f"""
            SELECT d.id, d.account_id, d.peer_id, d.username, d.title, d.phone,
                   d.lead_id, d.last_from_peer, d.last_message_at, d.last_message_preview,
                   d.ai_intent, {sla_col}, {bot_col},
                   l.name AS lead_name, l.company AS company,
                   l.status AS lead_status, l.airtable_status AS lead_airtable_status
            FROM dialogs d
            LEFT JOIN leads l ON l.id = d.lead_id
            WHERE d.peer_type = 'user'
              AND COALESCE(d.is_group, 0) = 0
              AND COALESCE(d.last_from_peer, 0) = 1
              AND d.ai_intent IN ('hot_positive', 'pricing_question', 'demo_request')
              AND d.last_message_at IS NOT NULL
              AND TRIM(d.last_message_at) != ''
        """
    else:
        sql = f"""
            SELECT d.id, d.account_id, d.peer_id, d.username, d.title, d.phone,
                   d.lead_id, d.last_from_peer, d.last_message_at, d.last_message_preview,
                   d.ai_intent, {sla_col}, {bot_col},
                   NULL AS lead_name, NULL AS company,
                   NULL AS lead_status, NULL AS lead_airtable_status
            FROM dialogs d
            WHERE d.peer_type = 'user'
              AND COALESCE(d.is_group, 0) = 0
              AND COALESCE(d.last_from_peer, 0) = 1
              AND d.ai_intent IN ('hot_positive', 'pricing_question', 'demo_request')
              AND d.last_message_at IS NOT NULL
              AND TRIM(d.last_message_at) != ''
        """

    rows = conn.execute(sql).fetchall()
    breaches: list[dict[str, Any]] = []

    for row in rows:
        d = as_dict(row)
        if bool(d.get("is_bot")):
            continue
        if is_closed_lead_status(d.get("lead_status"), d.get("lead_airtable_status")):
            continue

        inelig, _ = is_ineligible_reply_notify_peer(
            conn,
            peer_id=d.get("peer_id"),
            username=d.get("username"),
            phone=d.get("phone"),
            account_id=d.get("account_id"),
            is_bot=bool(d.get("is_bot")),
        )
        if inelig:
            continue

        backed_ok, _ = _check_lead_or_recipient_backing(
            conn,
            lead_id=d.get("lead_id"),
            peer_id=d.get("peer_id"),
            username=d.get("username"),
            phone=d.get("phone"),
            require_backing=True,
        )
        if not backed_ok:
            continue

        sla_level, wait_minutes = compute_dialog_sla(
            ai_intent=d.get("ai_intent"),
            last_from_peer=d.get("last_from_peer"),
            last_message_at=d.get("last_message_at"),
            lead_status=d.get("lead_status"),
            lead_airtable_status=d.get("lead_airtable_status"),
            is_group=0,
            is_bot=d.get("is_bot"),
            warn_min=warn_min,
            alert_min=alert_min,
            now_utc=now_dt,
        )
        if wait_minutes is None or wait_minutes < float(warn_min):
            continue

        sla_alerted_at = d.get("sla_alerted_at")
        last_msg_at = str(d.get("last_message_at") or "")
        already_alerted = bool(
            sla_alerted_at and _norm_ts(str(sla_alerted_at)) >= _norm_ts(last_msg_at)
        )
        alert_due = bool(wait_minutes >= float(alert_min) and not already_alerted)

        breaches.append(
            {
                "dialog_id": int(d["id"]),
                "account_id": int(d["account_id"]),
                "peer_id": int(d["peer_id"]),
                "lead_id": int(d["lead_id"]) if d.get("lead_id") is not None else None,
                "username": d.get("username"),
                "title": str(d.get("title") or d.get("lead_name") or ""),
                "lead_name": str(d.get("lead_name") or d.get("title") or ""),
                "company": d.get("company"),
                "ai_intent": str(d.get("ai_intent") or ""),
                "last_message_at": last_msg_at,
                "last_message_preview": str(d.get("last_message_preview") or ""),
                "sla_alerted_at": sla_alerted_at,
                "sla_wait_minutes": wait_minutes,
                "sla_level": sla_level,
                "alert_due": alert_due,
            }
        )

    breaches.sort(key=lambda b: (-float(b["sla_wait_minutes"]), int(b["dialog_id"])))
    return breaches


def reclassify_recent_noise_dialogs(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Re-triage recent peer-awaiting dialogs stuck with NULL/noise ai_intent without mutating DNC/OOO."""
    ensure_ai_inbox_columns(conn)
    if not _table_exists(conn, "dialogs"):
        return {"ok": False, "error": "missing_dialogs_table", "checked": 0, "updated": 0}

    dlg_cols = {r[1] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()}
    if "ai_intent" not in dlg_cols:
        return {"ok": False, "error": "missing_ai_intent_column", "checked": 0, "updated": 0}

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat()
    has_is_group = "is_group" in dlg_cols
    has_is_bot = "is_bot" in dlg_cols
    group_clause = "AND COALESCE(d.is_group, 0) = 0" if has_is_group else ""
    bot_clause = "AND COALESCE(d.is_bot, 0) = 0" if has_is_bot else ""

    rows = conn.execute(
        f"""
        SELECT d.id, d.ai_intent, d.last_message_preview, d.last_message_at
        FROM dialogs d
        WHERE COALESCE(d.last_from_peer, 0) = 1
          {group_clause}
          {bot_clause}
          AND d.last_message_at IS NOT NULL
          AND TRIM(d.last_message_at) != ''
          AND d.last_message_at >= ?
          AND (d.ai_intent IS NULL OR TRIM(d.ai_intent) = '' OR LOWER(TRIM(d.ai_intent)) = 'noise')
        ORDER BY d.last_message_at DESC
        """,
        (cutoff,),
    ).fetchall()

    has_messages = _table_exists(conn, "messages")
    now = utc_now()
    checked = 0
    updated = 0
    upgraded_by_intent: dict[str, int] = {}
    sample_updates: list[dict[str, Any]] = []

    for row in rows:
        did = int(row["id"])
        checked += 1
        text = ""
        if has_messages:
            m_row = conn.execute(
                """
                SELECT text, transcript_text
                FROM messages
                WHERE dialog_id = ? AND LOWER(COALESCE(direction, '')) = 'in'
                ORDER BY sent_at DESC, id DESC
                LIMIT 1
                """,
                (did,),
            ).fetchone()
            if m_row is not None:
                text = str(m_row["text"] or m_row["transcript_text"] or "").strip()
        if not text:
            text = str(row["last_message_preview"] or "").strip()
        if not text:
            continue

        res = classify_incoming_intent(text)
        new_intent = str(res.get("intent") or "noise").strip().lower()
        if new_intent in ("noise", "not_interested", "later_ooo") or new_intent not in VALID_INTENTS:
            continue

        upgraded_by_intent[new_intent] = upgraded_by_intent.get(new_intent, 0) + 1
        updated += 1
        if len(sample_updates) < 25:
            sample_updates.append(
                {
                    "dialog_id": did,
                    "old_intent": row["ai_intent"] or "noise",
                    "new_intent": new_intent,
                    "text": text[:100],
                }
            )
        if not dry_run and not _is_readonly_sqlite(conn):
            conn.execute(
                """
                UPDATE dialogs
                SET ai_intent = ?,
                    ai_intent_confidence = ?,
                    ai_intent_updated_at = ?
                WHERE id = ?
                """,
                (new_intent, float(res.get("confidence") or 0.85), now, did),
            )

    if not dry_run and updated > 0 and not _is_readonly_sqlite(conn):
        conn.commit()

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "checked": checked,
        "updated": updated,
        "upgraded_by_intent": upgraded_by_intent,
        "samples": sample_updates,
    }
