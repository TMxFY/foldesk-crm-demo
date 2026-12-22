import json
import math
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from app.db import (
    UNQUALIFIED_STATUS_ALIASES,
    as_dict,
    clean_tg_username,
    is_recipient_contacted_outreach,
    is_vacancy_campaign_meta,
    utc_now,
    utc_today,
)

STAGE_LABELS = {
    "queued": "В очереди / Не отправлено",
    "sent_unread": "Отправлено · Не прочитано",
    "read_no_reply": "Прочитано · Без ответа",
    "replied_no_call": "Ответил · Без созвона",
    "positive_or_call": "Интерес / Созвон / Сделка",
}

STAGE_ORDER = (
    "queued",
    "sent_unread",
    "read_no_reply",
    "replied_no_call",
    "positive_or_call",
)

VARIANT_LABELS = {
    "A": "Variant A · SoftUGC Pitch",
    "B": "Variant B · @Dre_Ghost_ Ego Break",
    "whale_egobreak": "Variant B · @Dre_Ghost_ Ego Break",
    "sonnet5_vlad_v1": "SoftUGC · Sonnet 5 (новый)",
    "vlad_softugc_v1": "SoftUGC · Шаблон Влада",
    "legacy_creatoros": "Старый архив (до ребрендинга)",
    "legacy_ceiling_hook": "Growth Ceiling (старый архив)",
    "custom_other": "Прочие шаблоны",
}

_POSITIVE_LEAD_STAGES = frozenset(
    {
        "qualified",
        "interested",
        "call_booked",
        "call_scheduled",
        "proposal",
        "won",
        "signed",
        "offer sent",
        "call scheduled",
        "call booked",
    }
)

_DISQUALIFIED_OR_LOST_STAGES = (
    frozenset({"lost", "cancelled", "canceled"}) | UNQUALIFIED_STATUS_ALIASES
)

_TARGET_CATEGORY_PATTERNS = re.compile(
    r"(?:\bsaas\b|\bai\b|\bweb3\b|crypto|крипт|\bdefi\b|\bcex\b|\bdex\b|"
    r"agency|агентств|e-?com|ecommerce|маркетплейс|edtech|онлайн-школ|"
    r"\bapp\b|mobile\s*app|fintech|финтех|game|gaming|gamedev|igaming|"
    r"\bb2b\b|devtools|\bпроп\b|\bprop\b)",
    re.IGNORECASE,
)

_VALID_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,31}$")

_NEGATIVE_REPLY_MARKERS = (
    "no thanks",
    "no, thanks",
    "not interested",
    "don't need",
    "dont need",
    "unsubscribe",
    "не актуально",
    "неактуально",
    "не интересно",
    "неинтересно",
    "не надо",
    "спасибо, нет",
    "нет, спасибо",
)

_NEGATIVE_REPLY_WORDS_RE = re.compile(r"\b(?:stop|pass)\b", re.IGNORECASE)

_PRICING_MARKERS = (
    "how much",
    "сколько стоит",
    "прайс",
    "стоимост",
)
_PRICING_WORDS_RE = re.compile(r"\b(?:price|pricing|cost|budget|rate|цена|условия)\b", re.IGNORECASE)

_DEMO_REQUEST_MARKERS = (
    "материал",
    "пример",
    "кейс",
    "портфолио",
    "подробнее",
    "презентац",
)
_DEMO_REQUEST_WORDS_RE = re.compile(
    r"\b(?:materials?|examples?|cases?|portfolio|deck|details)\b",
    re.IGNORECASE,
)

_POSITIVE_SIGNAL_PHRASES = (
    "let's talk",
    "lets talk",
    "calendly",
    "cal.com",
    "скинь",
    "давай",
    "интересно",
    "покажи",
)
_POSITIVE_SIGNAL_WORDS_RE = re.compile(
    r"\b(?:send|demo|reels|sure|yes|interested|call)\b",
    re.IGNORECASE,
)


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(row[1]) for row in rows}


def _safe_int(val, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return int(val) if isinstance(val, bool) else default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def ensure_funnel_columns(conn: sqlite3.Connection) -> None:
    changed = False
    dialog_cols = _table_columns(conn, "dialogs")
    if dialog_cols and "read_outbox_max_id" not in dialog_cols:
        conn.execute("ALTER TABLE dialogs ADD COLUMN read_outbox_max_id INTEGER DEFAULT 0")
        changed = True
    if dialog_cols and "read_inbox_max_id" not in dialog_cols:
        conn.execute("ALTER TABLE dialogs ADD COLUMN read_inbox_max_id INTEGER DEFAULT 0")
        changed = True

    rec_cols = _table_columns(conn, "campaign_recipients")
    if rec_cols:
        wanted_rec_cols = (
            ("read_at", "TEXT"),
            ("variant_key", "TEXT"),
            ("pain_angle", "TEXT"),
            ("quality_score", "INTEGER"),
            ("added_date", "TEXT"),
        )
        for col_name, col_type in wanted_rec_cols:
            if col_name not in rec_cols:
                conn.execute(f"ALTER TABLE campaign_recipients ADD COLUMN {col_name} {col_type}")
                changed = True

    if changed:
        conn.commit()


_HYGIENE_V11_ERRORS = frozenset(
    {
        "uncontacted_personal_chat_hygiene_v11",
        "pre_softugc_personal_dm_hygiene_v11",
    }
)


def _norm_ts(value: object) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    if len(s) >= 11 and s[10] == " ":
        s = s[:10] + "T" + s[11:]
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return (
            dt.strftime("%Y-%m-%dT%H:%M:%S.%f")
            if dt.microsecond
            else dt.strftime("%Y-%m-%dT%H:%M:%S")
        )
    except ValueError:
        return s.replace(" ", "T")


def _norm_phone_15(value: str | None) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-15:] if len(digits) >= 7 else ""


def is_vacancy_campaign_name(
    name: str | None, leadgen_sources_json: str | None = None
) -> bool:
    return is_vacancy_campaign_meta(name, leadgen_sources_json)


def _clean_username(raw: str | None) -> str:
    return clean_tg_username(raw)


def _parse_extra(raw_json: str | None) -> dict:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _first_nonempty(*values) -> str:
    for v in values:
        if v is None:
            continue
        s = str(v).strip()
        if s and s.lower() not in ("-", "none", "null", "n/a", "nan", "нет"):
            return s
    return ""


def _has_valid_website(raw_site: str) -> bool:
    if not raw_site or "." not in raw_site:
        return False
    low = raw_site.lower()
    if low.startswith(("t.me/", "https://t.me/", "http://t.me/", "@")):
        return False
    return True


def apply_read_outbox_update(
    conn: sqlite3.Connection,
    account_id: int | None,
    peer_id: int,
    max_id: int,
    read_at: str | None = None,
    commit: bool = True,
) -> int:
    ensure_funnel_columns(conn)
    try:
        peer_int = int(peer_id)
        max_int = int(max_id)
    except (TypeError, ValueError):
        return 0
    if peer_int <= 0 or max_int <= 0:
        return 0

    stamp = read_at or utc_now()
    if account_id is not None:
        conn.execute(
            """
            UPDATE dialogs
            SET read_outbox_max_id = CASE
                    WHEN COALESCE(read_outbox_max_id, 0) < ? THEN ?
                    ELSE COALESCE(read_outbox_max_id, 0)
                END,
                updated_at = ?
            WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
            """,
            (max_int, max_int, stamp, int(account_id), peer_int),
        )
        dlg_rows = conn.execute(
            """
            SELECT id, account_id, peer_id, username, lead_id, COALESCE(read_outbox_max_id, 0) AS read_outbox_max_id
            FROM dialogs
            WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
            """,
            (int(account_id), peer_int),
        ).fetchall()
    else:
        conn.execute(
            """
            UPDATE dialogs
            SET read_outbox_max_id = CASE
                    WHEN COALESCE(read_outbox_max_id, 0) < ? THEN ?
                    ELSE COALESCE(read_outbox_max_id, 0)
                END,
                updated_at = ?
            WHERE peer_type = 'user' AND peer_id = ?
            """,
            (max_int, max_int, stamp, peer_int),
        )
        dlg_rows = conn.execute(
            """
            SELECT id, account_id, peer_id, username, lead_id, COALESCE(read_outbox_max_id, 0) AS read_outbox_max_id
            FROM dialogs
            WHERE peer_type = 'user' AND peer_id = ?
            """,
            (peer_int,),
        ).fetchall()

    updated_recipients = 0
    for dlg in dlg_rows:
        dlg_id = _safe_int(dlg["id"])
        if dlg_id <= 0:
            continue
        eff_max = max(max_int, _safe_int(dlg["read_outbox_max_id"]))
        out_row = conn.execute(
            """
            SELECT COALESCE(MAX(telegram_message_id), 0) AS max_out_id
            FROM messages
            WHERE dialog_id = ? AND direction = 'out' AND telegram_message_id > 0
            """,
            (dlg_id,),
        ).fetchone()
        last_out_id = int(out_row["max_out_id"] or 0) if out_row else 0
        if last_out_id <= 0 or eff_max < last_out_id:
            continue

        clauses = ["telegram_user_id = ?"]
        params: list = [stamp, stamp, peer_int]
        if dlg["lead_id"] is not None:
            clauses.append("lead_id = ?")
            params.append(int(dlg["lead_id"]))
        clean_un = _clean_username(dlg["username"])
        if clean_un:
            clauses.append("lower(username) = lower(?)")
            params.append(clean_un)

        match_sql = " OR ".join(clauses)
        cur = conn.execute(
            f"""
            UPDATE campaign_recipients
            SET read_at = COALESCE(read_at, ?),
                updated_at = ?
            WHERE read_at IS NULL
              AND (current_step >= 1 OR last_sent_at IS NOT NULL)
              AND ({match_sql})
            """,
            params,
        )
        updated_recipients += int(cur.rowcount or 0)

    if commit:
        conn.commit()
    return updated_recipients


def sync_dialog_read_receipts(
    conn: sqlite3.Connection,
    account_id: int | None = None,
    people: list[dict] | None = None,
) -> int:
    ensure_funnel_columns(conn)
    updated = 0
    if people is not None:
        for item in people:
            if not isinstance(item, dict):
                continue
            peer_id = _safe_int(item.get("telegram_user_id") or item.get("peer_id"))
            max_id = _safe_int(item.get("read_outbox_max_id"))
            if peer_id <= 0 or max_id <= 0:
                continue
            updated += apply_read_outbox_update(
                conn,
                account_id,
                peer_id,
                max_id,
                commit=False,
            )
        conn.commit()
        return updated

    sql = """
        SELECT account_id, peer_id, COALESCE(read_outbox_max_id, 0) AS read_outbox_max_id
        FROM dialogs
        WHERE peer_type = 'user' AND COALESCE(read_outbox_max_id, 0) > 0
          AND account_id IS NOT NULL AND peer_id IS NOT NULL
    """
    params: tuple = ()
    if account_id is not None:
        sql += " AND account_id = ?"
        params = (_safe_int(account_id),)
    for row in conn.execute(sql, params).fetchall():
        acc_val = _safe_int(row["account_id"])
        peer_val = _safe_int(row["peer_id"])
        max_val = _safe_int(row["read_outbox_max_id"])
        if acc_val <= 0 or peer_val <= 0 or max_val <= 0:
            continue
        updated += apply_read_outbox_update(
            conn,
            acc_val,
            peer_val,
            max_val,
            commit=False,
        )
    conn.commit()
    return updated


def compute_icp_quality(
    *,
    website: str,
    their_angle: str,
    username: str,
    category: str,
    step1_text: str,
    explicit_score: int | None = None,
) -> tuple[int, str]:
    if explicit_score is not None:
        score = max(0, min(100, int(explicit_score)))
    else:
        score = 0
        if _has_valid_website(website):
            score += 25
        if len(their_angle.strip()) >= 25:
            score += 25
        clean_un = _clean_username(username)
        if clean_un and _VALID_HANDLE_RE.fullmatch(clean_un):
            score += 20
        if category and _TARGET_CATEGORY_PATTERNS.search(category):
            score += 15
        s1_low = (step1_text or "").lower()
        if "softugc" in s1_low and "183.5m" in s1_low and "revshare or cpa" in s1_low:
            score += 15

    if score >= 80:
        tier = "A"
    elif score >= 60:
        tier = "B"
    else:
        tier = "C"
    return score, tier


def resolve_variant_and_pain(
    *,
    explicit_variant_key: str | None,
    explicit_pain_angle: str | None,
    step1_text: str,
    category: str,
    hook: str,
    extra: dict,
) -> tuple[str, str, str]:
    raw_vk = str(explicit_variant_key or extra.get("variant_key") or "").strip()
    s1 = step1_text or ""
    s1_low = s1.lower()

    if raw_vk:
        v_key = raw_vk
        v_label = VARIANT_LABELS.get(v_key, v_key)
    elif "softugc" in s1_low and "revshare or cpa" in s1_low:
        v_key = "vlad_softugc_v1"
        v_label = VARIANT_LABELS["vlad_softugc_v1"]
    elif "creatoros" in s1_low:
        v_key = "legacy_creatoros"
        v_label = VARIANT_LABELS["legacy_creatoros"]
    elif "if your user growth has hit a ceiling" in s1_low:
        v_key = "legacy_ceiling_hook"
        v_label = VARIANT_LABELS["legacy_ceiling_hook"]
    else:
        v_key = "custom_other"
        v_label = VARIANT_LABELS["custom_other"]

    raw_pain = _first_nonempty(explicit_pain_angle, extra.get("pain_angle"), extra.get("hook_format"))
    if raw_pain:
        pain_angle = raw_pain[:90]
    elif "13-40x" in s1_low or "expensive initial reach" in s1_low:
        pain_angle = "Дорогой охват → AI UGC сеть (RevShare/CPA)"
    elif "if your user growth has hit a ceiling" in s1_low or "cac" in s1_low:
        pain_angle = "Потолок роста / высокий CAC"
    elif "organic ig/tiktok reels" in s1_low:
        pain_angle = "Органика Reels / TikTok под продукт"
    elif "revshare" in s1_low or "cpa" in s1_low:
        pain_angle = "Performance органика (RevShare / CPA)"
    elif hook and len(hook.strip()) <= 80:
        pain_angle = hook.strip()
    elif category:
        pain_angle = f"Аутрич · {category[:45]}"
    else:
        pain_angle = "Прямой B2B-аутрич"

    return v_key, v_label, pain_angle


def _is_negative_reply(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return False
    if any(m in low for m in _NEGATIVE_REPLY_MARKERS):
        return True
    return bool(_NEGATIVE_REPLY_WORDS_RE.search(low))


def _is_pricing_reply(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return False
    if any(m in low for m in _PRICING_MARKERS):
        return True
    return bool(_PRICING_WORDS_RE.search(low))


def _is_demo_request_reply(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return False
    if any(m in low for m in _DEMO_REQUEST_MARKERS):
        return True
    return bool(_DEMO_REQUEST_WORDS_RE.search(low))


def _has_positive_reply_signal(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return False
    if _is_negative_reply(low):
        return False
    if any(
        neg in low
        for neg in (
            "don't send",
            "dont send",
            "do not send",
            "no call",
            "not sure",
            "не скидывай",
            "не присылай",
        )
    ):
        return False
    # Pure pricing inquiry without explicit call/yes signal stays in replied_no_call (pricing_question)
    has_explicit_call_or_yes = (
        any(p in low for p in _POSITIVE_SIGNAL_PHRASES)
        or bool(_POSITIVE_SIGNAL_WORDS_RE.search(low))
    )
    if not has_explicit_call_or_yes:
        return False
    if _is_pricing_reply(low) and not any(
        k in low
        for k in ("calendly", "cal.com", "let's talk", "lets talk", "sure", "yes", "давай", "интересно", "reels", "demo")
    ):
        return False
    return True


def _diagnose_lead(
    *,
    stage: str,
    status: str,
    error_text: str | None,
    current_step: int,
    dialog_read_outbox_max_id: int,
    last_inbound_text: str,
) -> tuple[str, str]:
    step_num = max(1, int(current_step or 1))
    if stage == "queued":
        if status == "failed":
            err = (error_text or "").strip() or "Ошибка отправки"
            return "send_failed", err
        return "queued_ready", "Готов к запуску (персонализированный аутрич Step 1 в очереди)"

    if stage == "sent_unread":
        if int(dialog_read_outbox_max_id or 0) <= 0:
            return (
                "unread_mtproto_pending",
                f"Отправлен Step {step_num} · нет ответа (ждёт прочтения / синхронизации MTProto)",
            )
        return "sent_not_opened", f"Отправлен Step {step_num}, лид ещё не открыл сообщение"

    if stage == "read_no_reply":
        if int(current_step or 1) < 3:
            return (
                "read_awaiting_followup",
                f"Прочитал Step {step_num}, не ответил — по воронке дожимается следующим фоллоу-апом",
            )
        return (
            "read_sequence_exhausted",
            "Прочитал всю цепочку (3 касания) без ответа — угол боли не зацепил",
        )

    if stage == "replied_no_call":
        if _is_negative_reply(last_inbound_text):
            return "declined", "Отказ: написал, что сейчас неактуально"
        if _is_pricing_reply(last_inbound_text):
            return "pricing_question", "Спросил про стоимость/условия, но не закрыт на созвон"
        if _is_demo_request_reply(last_inbound_text):
            return (
                "awaiting_demo",
                "Запросил 3 демо-рилса / примеры — отправить рилсы и предложить слот",
            )
        return (
            "stalled_after_reply",
            "Ответил в диалоге, но диалог остановился до назначения созвона — нужен ручной фоллоу-ап",
        )

    return "positive_or_call", "Целевой лид: проявил интерес / обсуждение демо или созвона"


def _pct(num: int, den: int) -> float:
    if den <= 0:
        return 0.0
    return round((num / den) * 100.0, 1)


def get_outreach_funnel(
    conn: sqlite3.Connection,
    campaign_id: int | None = None,
    days: int = 14,
    stage: str = "all",
    variant: str = "all",
    q: str = "",
    limit: int = 150,
) -> dict:
    ensure_funnel_columns(conn)

    all_camp_rows = conn.execute(
        "SELECT id, name, status, account_id, leadgen_sources_json FROM campaigns ORDER BY id DESC"
    ).fetchall()
    campaigns_meta = []
    camp_by_id: dict[int, dict] = {}
    for row in all_camp_rows:
        cd = as_dict(row)
        cid = int(cd["id"])
        is_b2b = not is_vacancy_campaign_meta(cd.get("name"), cd.get("leadgen_sources_json"))
        item = {
            "id": cid,
            "name": cd.get("name") or f"Кампания #{cid}",
            "status": cd.get("status") or "draft",
            "account_id": cd.get("account_id"),
            "is_b2b": is_b2b,
        }
        campaigns_meta.append(item)
        camp_by_id[cid] = item

    if campaign_id is not None:
        selected_cids = [int(campaign_id)] if int(campaign_id) in camp_by_id else []
    else:
        selected_cids = [c["id"] for c in campaigns_meta if c["is_b2b"]]

    step1_tmpl_by_camp: dict[int, str] = {}
    if selected_cids:
        ph = ",".join("?" for _ in selected_cids)
        for srow in conn.execute(
            f"SELECT campaign_id, step_order, template_text FROM campaign_steps WHERE campaign_id IN ({ph}) AND step_order = 1",
            selected_cids,
        ).fetchall():
            step1_tmpl_by_camp[int(srow["campaign_id"])] = str(srow["template_text"] or "")

    # Preload calendar events linked to leads
    calendar_lead_ids: set[int] = set()
    try:
        for crow in conn.execute(
            "SELECT DISTINCT lead_id FROM calendar_events WHERE lead_id IS NOT NULL AND COALESCE(status, 'scheduled') != 'cancelled'"
        ).fetchall():
            if crow["lead_id"] is not None:
                calendar_lead_ids.add(int(crow["lead_id"]))
    except sqlite3.OperationalError:
        pass

    # Preload user dialogs & message summaries in two linear passes (no N+1 queries)
    dialogs_by_id: dict[int, dict] = {}
    dialogs_by_lead_id: dict[int, list[dict]] = {}
    dialogs_by_peer_id: dict[int, list[dict]] = {}
    dialogs_by_uname: dict[str, list[dict]] = {}
    dialogs_by_phone: dict[str, list[dict]] = {}

    for drow in conn.execute(
        """
        SELECT id, account_id, peer_id, username, phone, lead_id,
               last_from_peer, last_message_at, last_message_preview,
               COALESCE(read_outbox_max_id, 0) AS read_outbox_max_id
        FROM dialogs
        WHERE peer_type = 'user'
        ORDER BY last_message_at DESC, id DESC
        """
    ).fetchall():
        dd = as_dict(drow)
        did = _safe_int(dd.get("id"))
        if did <= 0:
            continue
        dialogs_by_id[did] = dd
        lead_val = _safe_int(dd.get("lead_id"))
        if lead_val > 0:
            dialogs_by_lead_id.setdefault(lead_val, []).append(dd)
        peer_val = _safe_int(dd.get("peer_id"))
        if peer_val > 0:
            dialogs_by_peer_id.setdefault(peer_val, []).append(dd)
        un = _clean_username(dd.get("username")).lower()
        if un:
            dialogs_by_uname.setdefault(un, []).append(dd)
        ph_str = str(dd.get("phone") or "").strip()
        if ph_str:
            dialogs_by_phone.setdefault(ph_str, []).append(dd)
        ph15 = _norm_phone_15(dd.get("phone"))
        if ph15 and ph15 != ph_str:
            dialogs_by_phone.setdefault(ph15, []).append(dd)

    msg_stats_by_dlg: dict[int, dict] = {}
    if dialogs_by_id:
        for mrow in conn.execute(
            """
            SELECT dialog_id, direction, telegram_message_id, text, sent_at
            FROM messages
            ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') ASC, id ASC
            """
        ).fetchall():
            did = _safe_int(mrow["dialog_id"])
            if did <= 0 or did not in dialogs_by_id:
                continue
            st = msg_stats_by_dlg.get(did)
            if st is None:
                st = {
                    "first_out_at": None,
                    "last_out_at": None,
                    "last_out_msg_id": 0,
                    "last_out_text": None,
                    "last_in_at": None,
                    "last_in_text": None,
                    "last_in_after_out_text": None,
                    "has_in": False,
                    "has_in_after_out": False,
                }
                msg_stats_by_dlg[did] = st
            direction = mrow["direction"]
            sent_at = _norm_ts(mrow["sent_at"])
            txt = str(mrow["text"] or "").strip()
            tg_mid = _safe_int(mrow["telegram_message_id"])
            if direction == "out":
                if st["first_out_at"] is None or (sent_at and sent_at < st["first_out_at"]):
                    st["first_out_at"] = sent_at
                st["last_out_at"] = sent_at
                if tg_mid > st["last_out_msg_id"]:
                    st["last_out_msg_id"] = tg_mid
                if txt:
                    st["last_out_text"] = txt
            elif direction == "in":
                st["has_in"] = True
                if sent_at and (not st["last_in_at"] or sent_at >= st["last_in_at"]):
                    st["last_in_at"] = sent_at
                if txt:
                    st["last_in_text"] = txt
                if st["first_out_at"] is not None and sent_at and sent_at >= st["first_out_at"]:
                    st["has_in_after_out"] = True
                    if txt:
                        st["last_in_after_out_text"] = txt

    rec_rows = []
    if selected_cids:
        ph = ",".join("?" for _ in selected_cids)
        rec_rows = conn.execute(
            f"""
            SELECT cr.*,
                   l.status AS lead_status,
                   l.airtable_status AS lead_airtable_status,
                   l.url AS lead_url,
                   l.niche AS lead_niche,
                   l.lead_source AS lead_source_col,
                   l.company AS lead_company,
                   l.dialog_id AS lead_dialog_id
            FROM campaign_recipients cr
            LEFT JOIN leads l ON l.id = cr.lead_id
            WHERE cr.campaign_id IN ({ph})
            ORDER BY cr.id DESC
            """,
            selected_cids,
        ).fetchall()

    today_str = utc_today()
    try:
        today_dt = date.fromisoformat(today_str)
    except ValueError:
        today_dt = date.today()
        today_str = today_dt.isoformat()
    date_7d_cutoff = (today_dt - timedelta(days=6)).isoformat()
    safe_days = max(1, min(int(days or 14), 365))
    intake_cutoff = (today_dt - timedelta(days=safe_days - 1)).isoformat()

    evaluated: list[dict] = []

    for r in rec_rows:
        rd = as_dict(r)
        cid = int(rd["campaign_id"])
        camp_info = camp_by_id.get(cid, {})
        extra = _parse_extra(rd.get("extra_json"))

        username = _clean_username(rd.get("username"))
        company = _first_nonempty(
            rd.get("company"),
            rd.get("lead_company"),
            extra.get("company"),
            extra.get("Компания"),
            rd.get("name"),
        )
        website = _first_nonempty(
            rd.get("website"),
            extra.get("website"),
            extra.get("Сайт"),
            rd.get("lead_url"),
        )
        category = _first_nonempty(
            rd.get("category"),
            rd.get("lead_niche"),
            extra.get("category"),
            extra.get("Категория"),
            extra.get("niche"),
        )
        their_angle = _first_nonempty(
            rd.get("their_angle"),
            extra.get("their_angle"),
            extra.get("Их угол"),
            extra.get("what_they_do"),
        )
        source = _first_nonempty(
            rd.get("lead_source_col"),
            extra.get("source"),
            extra.get("lead_source"),
            extra.get("Источник"),
            camp_info.get("name"),
        )
        added_date = _first_nonempty(
            rd.get("added_date"),
            str(rd.get("created_at") or "")[:10],
        ) or today_str

        # Match linked dialogs (deduplicated, prioritizing sent/assigned/campaign account)
        pref_acc = (
            rd.get("sent_account_id")
            or rd.get("assigned_account_id")
            or camp_info.get("account_id")
        )
        candidate_dlgs: list[dict] = []
        seen_dids: set[int] = set()

        def _add_dlgs(items: list[dict] | None) -> None:
            if not items:
                return
            for item in items:
                did = int(item["id"])
                if did not in seen_dids:
                    seen_dids.add(did)
                    candidate_dlgs.append(item)

        if rd.get("lead_dialog_id") and int(rd["lead_dialog_id"]) in dialogs_by_id:
            _add_dlgs([dialogs_by_id[int(rd["lead_dialog_id"])]])
        if rd.get("lead_id") is not None:
            _add_dlgs(dialogs_by_lead_id.get(int(rd["lead_id"])))
        if rd.get("telegram_user_id") is not None:
            tid_int = int(rd["telegram_user_id"])
            if tid_int > 0 and not (900000 <= tid_int <= 999999):
                _add_dlgs(dialogs_by_peer_id.get(tid_int))
        if username:
            _add_dlgs(dialogs_by_uname.get(username.lower()))
        if rd.get("phone"):
            _add_dlgs(dialogs_by_phone.get(str(rd["phone"]).strip()))
            r_ph15 = _norm_phone_15(rd.get("phone"))
            if r_ph15:
                _add_dlgs(dialogs_by_phone.get(r_ph15))

        if pref_acc is not None and len(candidate_dlgs) > 1:
            pref_int = _safe_int(pref_acc)
            candidate_dlgs.sort(key=lambda d: 0 if _safe_int(d.get("account_id")) == pref_int else 1)

        primary_dialog_id = (_safe_int(candidate_dlgs[0].get("id")) or None) if candidate_dlgs else None
        max_read_outbox_id = 0
        dialog_read_confirmed = False
        has_msg_reply = False
        last_inbound_text = ""
        last_out_text_from_dlg = ""

        current_step = _safe_int(rd.get("current_step"))
        rec_status = str(rd.get("status") or "pending")
        last_sent_at = rd.get("last_sent_at")
        ref_sent_norm = _norm_ts(last_sent_at)
        err_txt = str(rd.get("error_text") or "").strip()
        is_hygiene_v11 = err_txt in _HYGIENE_V11_ERRORS
        has_sent_meta = is_recipient_contacted_outreach(
            rec_status, current_step, last_sent_at, err_txt
        )
        is_contacted_completed_or_failed = has_sent_meta and rec_status in (
            "completed",
            "failed",
        )

        if not is_hygiene_v11:
            for dlg in candidate_dlgs:
                did = _safe_int(dlg.get("id"))
                if did <= 0:
                    continue
                r_max = _safe_int(dlg.get("read_outbox_max_id"))
                if r_max > max_read_outbox_id:
                    max_read_outbox_id = r_max
                mst = msg_stats_by_dlg.get(did)
                dlg_last_at_norm = _norm_ts(dlg.get("last_message_at"))
                if mst:
                    if mst["last_out_text"] and not last_out_text_from_dlg:
                        last_out_text_from_dlg = mst["last_out_text"]
                    last_out_mid = _safe_int(mst["last_out_msg_id"])
                    if r_max > 0 and last_out_mid > 0 and r_max >= last_out_mid:
                        dialog_read_confirmed = True
                    if mst["has_in_after_out"]:
                        has_msg_reply = True
                        if mst["last_in_after_out_text"] and not last_inbound_text:
                            last_inbound_text = mst["last_in_after_out_text"]
                    elif has_sent_meta and mst["has_in"]:
                        last_in_at = str(mst.get("last_in_at") or "")
                        if is_contacted_completed_or_failed or (
                            mst["first_out_at"] is None
                            and ((not ref_sent_norm) or (last_in_at and last_in_at >= ref_sent_norm))
                        ):
                            has_msg_reply = True
                            if mst["last_in_text"] and not last_inbound_text:
                                last_inbound_text = mst["last_in_text"]
                if int(dlg.get("last_from_peer") or 0) == 1 and (
                    is_contacted_completed_or_failed
                    or (
                        has_sent_meta
                        and (
                            not ref_sent_norm
                            or not dlg_last_at_norm
                            or dlg_last_at_norm >= ref_sent_norm
                        )
                    )
                ):
                    has_msg_reply = True
                    prev_txt = str(dlg.get("last_message_preview") or "").strip()
                    if prev_txt and (
                        not last_inbound_text
                        or (
                            dlg_last_at_norm
                            and mst
                            and mst.get("last_in_at")
                            and dlg_last_at_norm > str(mst["last_in_at"])
                        )
                    ):
                        last_inbound_text = prev_txt

        has_sent = False if is_hygiene_v11 else (has_sent_meta or bool(last_out_text_from_dlg))

        if not last_inbound_text:
            last_inbound_text = _first_nonempty(
                extra.get("all_in_texts"),
                extra.get("first_in_text"),
            )

        step1_effective = _first_nonempty(
            rd.get("step1_text"),
            last_out_text_from_dlg if current_step == 1 else "",
            step1_tmpl_by_camp.get(cid, ""),
        )

        quality_score, quality_tier = compute_icp_quality(
            website=website,
            their_angle=their_angle,
            username=username,
            category=category,
            step1_text=step1_effective,
            explicit_score=rd.get("quality_score"),
        )

        variant_key, variant_label, pain_angle = resolve_variant_and_pain(
            explicit_variant_key=rd.get("variant_key"),
            explicit_pain_angle=rd.get("pain_angle"),
            step1_text=step1_effective,
            category=category,
            hook=str(rd.get("hook") or ""),
            extra=extra,
        )

        has_reply = (not is_hygiene_v11) and ((rec_status == "replied") or has_msg_reply)
        read_at_val = rd.get("read_at")
        is_read = (
            bool(read_at_val)
            or has_reply
            or dialog_read_confirmed
            or (extra.get("last_out_read") is True)
        )

        lead_stage_low = str(rd.get("lead_status") or "").strip().lower()
        lead_at_low = str(rd.get("lead_airtable_status") or "").strip().lower()
        lead_id_val = int(rd["lead_id"]) if rd.get("lead_id") is not None else None
        is_positive_or_call = (
            lead_stage_low not in _DISQUALIFIED_OR_LOST_STAGES
            and lead_at_low not in _DISQUALIFIED_OR_LOST_STAGES
        ) and (
            (lead_stage_low in _POSITIVE_LEAD_STAGES)
            or (lead_id_val is not None and lead_id_val in calendar_lead_ids)
            or (has_reply and _has_positive_reply_signal(last_inbound_text))
        )

        if is_positive_or_call:
            stage_key = "positive_or_call"
        elif has_reply:
            stage_key = "replied_no_call"
        elif not has_sent:
            stage_key = "queued"
        elif is_read:
            stage_key = "read_no_reply"
        else:
            stage_key = "sent_unread"

        reason_code, reason_label = _diagnose_lead(
            stage=stage_key,
            status=rec_status,
            error_text=rd.get("error_text"),
            current_step=current_step,
            dialog_read_outbox_max_id=max_read_outbox_id,
            last_inbound_text=last_inbound_text,
        )

        evaluated.append(
            {
                "id": int(rd["id"]),
                "lead_id": lead_id_val,
                "campaign_id": cid,
                "campaign_name": camp_info.get("name") or f"Кампания #{cid}",
                "username": username,
                "name": rd.get("name") or company or username,
                "company": company,
                "category": category,
                "website": website,
                "source": source,
                "added_date": added_date,
                "quality_score": quality_score,
                "quality_tier": quality_tier,
                "variant_key": variant_key,
                "variant_label": variant_label,
                "pain_angle": pain_angle,
                "current_step": current_step,
                "status": rec_status,
                "stage": stage_key,
                "stage_label": STAGE_LABELS[stage_key],
                "reason_code": reason_code,
                "reason_label": reason_label,
                "last_sent_at": last_sent_at,
                "read_at": read_at_val,
                "is_read": is_read,
                "has_reply": has_reply,
                "last_inbound_text": last_inbound_text[:300] if last_inbound_text else "",
                "step1_preview": step1_effective[:500] if step1_effective else "",
                "dialog_id": primary_dialog_id,
            }
        )

    # 1. Summary (SSOT across selected campaign scope)
    stages_counts = {k: 0 for k in STAGE_ORDER}
    tiers_counts = {"A": 0, "B": 0, "C": 0}
    added_today = 0
    added_7d = 0
    quality_sum = 0

    for item in evaluated:
        stages_counts[item["stage"]] += 1
        tiers_counts[item["quality_tier"]] += 1
        quality_sum += int(item["quality_score"])
        ad = item["added_date"]
        if ad == today_str:
            added_today += 1
        if ad >= date_7d_cutoff:
            added_7d += 1

    total_leads = len(evaluated)
    contacted_total = total_leads - stages_counts["queued"]
    read_total = (
        stages_counts["read_no_reply"]
        + stages_counts["replied_no_call"]
        + stages_counts["positive_or_call"]
    )
    replied_total = stages_counts["replied_no_call"] + stages_counts["positive_or_call"]
    positive_total = stages_counts["positive_or_call"]

    summary = {
        "total_leads": total_leads,
        "added_today": added_today,
        "added_7d": added_7d,
        "avg_quality_score": round(quality_sum / total_leads, 1) if total_leads > 0 else 0.0,
        "quality_tiers": tiers_counts,
        "contacted_total": contacted_total,
        "read_total": read_total,
        "replied_total": replied_total,
        "positive_or_call_total": positive_total,
        "read_rate_pct": _pct(read_total, contacted_total),
        "reply_rate_pct": _pct(replied_total, contacted_total),
        "positive_rate_pct": _pct(positive_total, contacted_total),
        "stages": stages_counts,
    }

    # 2. Daily Intake
    intake_buckets: dict[str, dict] = {}
    for item in evaluated:
        day_key = item["added_date"]
        b = intake_buckets.get(day_key)
        if b is None:
            b = {"date": day_key, "added_count": 0, "q_sum": 0, "tier_a_count": 0, "sources": {}}
            intake_buckets[day_key] = b
        b["added_count"] += 1
        b["q_sum"] += int(item["quality_score"])
        if item["quality_tier"] == "A":
            b["tier_a_count"] += 1
        src = item["source"] or "Не указан"
        b["sources"][src] = b["sources"].get(src, 0) + 1

    all_days_sorted = sorted(intake_buckets.values(), key=lambda x: x["date"], reverse=True)
    window_days = [b for b in all_days_sorted if b["date"] >= intake_cutoff]
    chosen_days = window_days if window_days else all_days_sorted[:safe_days]
    daily_intake = [
        {
            "date": b["date"],
            "added_count": b["added_count"],
            "avg_quality": round(b["q_sum"] / b["added_count"], 1) if b["added_count"] else 0.0,
            "tier_a_count": b["tier_a_count"],
            "sources": b["sources"],
        }
        for b in chosen_days
    ]

    # 3. Variant Stats
    var_buckets: dict[str, dict] = {}
    for item in evaluated:
        vk = item["variant_key"]
        vb = var_buckets.get(vk)
        if vb is None:
            vb = {
                "variant_key": vk,
                "label": item["variant_label"],
                "total_leads": 0,
                "queued": 0,
                "sent": 0,
                "read": 0,
                "replied": 0,
                "positive_or_call": 0,
            }
            var_buckets[vk] = vb
        vb["total_leads"] += 1
        st_key = item["stage"]
        if st_key == "queued":
            vb["queued"] += 1
        else:
            vb["sent"] += 1
            if st_key in ("read_no_reply", "replied_no_call", "positive_or_call"):
                vb["read"] += 1
            if st_key in ("replied_no_call", "positive_or_call"):
                vb["replied"] += 1
            if st_key == "positive_or_call":
                vb["positive_or_call"] += 1

    variant_stats = []
    for vb in sorted(var_buckets.values(), key=lambda x: (-x["total_leads"], x["variant_key"])):
        sent_n = vb["sent"]
        variant_stats.append(
            {
                "variant_key": vb["variant_key"],
                "label": vb["label"],
                "total_leads": vb["total_leads"],
                "queued": vb["queued"],
                "sent": sent_n,
                "read": vb["read"],
                "read_rate_pct": _pct(vb["read"], sent_n),
                "replied": vb["replied"],
                "reply_rate_pct": _pct(vb["replied"], sent_n),
                "positive_or_call": vb["positive_or_call"],
                "positive_rate_pct": _pct(vb["positive_or_call"], sent_n),
            }
        )

    # 4. Step Stats & Drop-off Reasons
    step_defs = (
        (1, "Step 1 — Первое касание"),
        (2, "Step 2 — Фоллоу-ап 1"),
        (3, "Step 3 — Фоллоу-ап 2"),
    )
    steps_summary = []
    for step_no, step_title in step_defs:
        if step_no == 1:
            reached_items = [x for x in evaluated if x["stage"] != "queued" or x["current_step"] >= 1]
            at_step_items = [x for x in reached_items if max(1, int(x["current_step"] or 1)) == 1]
        elif step_no == 2:
            reached_items = [x for x in evaluated if int(x["current_step"] or 0) >= 2]
            at_step_items = [x for x in reached_items if int(x["current_step"] or 0) == 2]
        else:
            reached_items = [x for x in evaluated if int(x["current_step"] or 0) >= 3]
            at_step_items = [x for x in reached_items if int(x["current_step"] or 0) >= 3]

        reached_n = len(reached_items)
        read_n = sum(
            1
            for x in reached_items
            if x["stage"] in ("read_no_reply", "replied_no_call", "positive_or_call")
        )
        replied_n = sum(
            1 for x in at_step_items if x["stage"] in ("replied_no_call", "positive_or_call")
        )
        pos_n = sum(1 for x in at_step_items if x["stage"] == "positive_or_call")
        stopped_n = sum(
            1 for x in at_step_items if x["stage"] in ("sent_unread", "read_no_reply", "replied_no_call")
        )
        steps_summary.append(
            {
                "step": step_no,
                "label": step_title,
                "reached": reached_n,
                "at_step": len(at_step_items),
                "stopped_here": stopped_n,
                "read": read_n,
                "replied": replied_n,
                "positive_or_call": pos_n,
                "reply_rate_pct": _pct(replied_n, reached_n),
            }
        )

    dropoff_map: dict[tuple[str, str], dict] = {}
    dropoff_pool_total = 0
    for item in evaluated:
        st_key = item["stage"]
        if st_key in ("sent_unread", "read_no_reply", "replied_no_call") or (
            st_key == "queued" and item["reason_code"] == "send_failed"
        ):
            dropoff_pool_total += 1
            k = (item["reason_code"], item["reason_label"])
            entry = dropoff_map.get(k)
            if entry is None:
                entry = {
                    "reason_code": item["reason_code"],
                    "reason_label": item["reason_label"],
                    "stage": st_key,
                    "count": 0,
                }
                dropoff_map[k] = entry
            entry["count"] += 1

    dropoff_reasons = [
        {
            "reason_code": e["reason_code"],
            "reason_label": e["reason_label"],
            "stage": e["stage"],
            "count": e["count"],
            "share_pct": _pct(e["count"], dropoff_pool_total),
        }
        for e in sorted(dropoff_map.values(), key=lambda x: (-x["count"], x["reason_code"]))
    ]

    step_stats = {
        "steps": steps_summary,
        "dropoff_reasons": dropoff_reasons,
    }

    # 5. Filtered Leads List
    wanted_stage = str(stage or "all").strip()
    wanted_variant = str(variant or "all").strip()
    needle = str(q or "").strip().casefold()
    safe_limit = max(1, min(int(limit or 150), 1000))

    filtered = []
    for item in evaluated:
        if wanted_stage and wanted_stage != "all" and item["stage"] != wanted_stage:
            continue
        if wanted_variant and wanted_variant != "all" and item["variant_key"] != wanted_variant:
            continue
        if needle:
            blob = " ".join(
                (
                    item["username"],
                    item["company"],
                    str(item.get("name") or ""),
                    item["website"],
                    item["category"],
                    item["source"],
                    item["variant_label"],
                    item["reason_label"],
                    item["last_inbound_text"],
                )
            ).casefold()
            if needle not in blob:
                continue
        filtered.append(item)

    filtered.sort(key=lambda x: (x["added_date"], x["id"]), reverse=True)
    leads_out = [
        {
            "id": x["id"],
            "lead_id": x["lead_id"],
            "campaign_id": x["campaign_id"],
            "campaign_name": x["campaign_name"],
            "username": x["username"],
            "name": x["name"],
            "company": x["company"],
            "category": x["category"],
            "website": x["website"],
            "source": x["source"],
            "added_date": x["added_date"],
            "quality_score": x["quality_score"],
            "quality_tier": x["quality_tier"],
            "variant_key": x["variant_key"],
            "variant_label": x["variant_label"],
            "pain_angle": x["pain_angle"],
            "current_step": x["current_step"],
            "stage": x["stage"],
            "stage_label": x["stage_label"],
            "reason_code": x["reason_code"],
            "reason_label": x["reason_label"],
            "last_sent_at": x["last_sent_at"],
            "read_at": x["read_at"],
            "last_inbound_text": x["last_inbound_text"],
            "step1_preview": x["step1_preview"],
            "dialog_id": x["dialog_id"],
        }
        for x in filtered[:safe_limit]
    ]

    return {
        "summary": summary,
        "daily_intake": daily_intake,
        "variant_stats": variant_stats,
        "step_stats": step_stats,
        "leads": leads_out,
        "filtered_total": len(filtered),
        "campaigns": campaigns_meta,
    }


def sync_untouched_recipient_drafts(
    conn: sqlite3.Connection, items: list[dict]
) -> dict:
    """Bulk-apply generated claude-sonnet-5 drafts ONLY to untouched step=0 B2B recipients."""
    ensure_funnel_columns(conn)
    now = utc_now()

    camp_rows = conn.execute("SELECT id, name, leadgen_sources_json FROM campaigns").fetchall()
    b2b_cids = {
        int(c["id"])
        for c in camp_rows
        if not is_vacancy_campaign_meta(c["name"], c["leadgen_sources_json"])
    }
    if not b2b_cids or not items:
        return {"ok": True, "updated": 0, "skipped": len(items or [])}

    placeholders = ",".join("?" for _ in b2b_cids)
    untouched_rows = conn.execute(
        f"""
        SELECT id, campaign_id, username, company, their_angle, extra_json, current_step, status, last_sent_at
        FROM campaign_recipients
        WHERE campaign_id IN ({placeholders})
          AND COALESCE(current_step, 0) = 0
          AND last_sent_at IS NULL
          AND status NOT IN ('in_progress', 'completed', 'replied')
        """,
        tuple(sorted(b2b_cids)),
    ).fetchall()

    by_id: dict[int, dict] = {}
    by_uname: dict[str, list[dict]] = {}
    for row in untouched_rows:
        d = dict(row)
        by_id[int(d["id"])] = d
        u = str(d.get("username") or "").strip().lstrip("@").lower()
        if u:
            by_uname.setdefault(u, []).append(d)

    updated_ids: set[int] = set()
    skipped = 0

    from app.outreach import _clean_step1_text

    for obj in items:
        if not isinstance(obj, dict):
            skipped += 1
            continue
        comp_hint = str(obj.get("company") or "").strip()
        raw_s1 = str(obj.get("step1_text") or "").strip()
        step1_clean, s1_err = _clean_step1_text(raw_s1, comp_hint)
        step1_text = (step1_clean or "").strip()
        if not step1_text or s1_err:
            skipped += 1
            continue

        targets: list[dict] = []
        rid_raw = obj.get("recipient_id")
        if rid_raw is not None:
            try:
                rid = int(rid_raw)
                if rid in by_id:
                    targets.append(by_id[rid])
            except (TypeError, ValueError):
                pass
        u = str(obj.get("username") or "").strip().lstrip("@").lower()
        if u and u in by_uname:
            for cand in by_uname[u]:
                if int(cand["id"]) not in {int(t["id"]) for t in targets}:
                    targets.append(cand)

        if not targets:
            skipped += 1
            continue

        aud = str(obj.get("audience") or "").strip().lower() or "users"
        vkey = str(obj.get("variant_key") or "sonnet5_vlad_v1").strip()
        pangle = str(obj.get("pain_angle") or "").strip() or None

        for target in targets:
            tid = int(target["id"])
            extra: dict = {}
            if target.get("extra_json"):
                try:
                    parsed = json.loads(target["extra_json"])
                    if isinstance(parsed, dict):
                        extra = parsed
                except Exception:
                    extra = {}
            extra["audience"] = aud
            extra["variant_key"] = vkey
            if pangle:
                extra["pain_angle"] = pangle

            comp = str(obj.get("company") or "").strip() or target.get("company")
            t_angle = str(obj.get("their_angle") or "").strip() or target.get("their_angle")
            conn.execute(
                """
                UPDATE campaign_recipients
                SET company = ?,
                    their_angle = ?,
                    hook = NULL,
                    step1_text = ?,
                    step2_text = NULL,
                    step3_text = NULL,
                    variant_key = ?,
                    pain_angle = ?,
                    extra_json = ?,
                    status = 'pending',
                    error_text = NULL,
                    updated_at = ?
                WHERE id = ?
                  AND COALESCE(current_step, 0) = 0
                  AND last_sent_at IS NULL
                  AND status NOT IN ('in_progress', 'completed', 'replied')
                """,
                (
                    comp,
                    t_angle,
                    step1_text,
                    vkey,
                    pangle,
                    json.dumps(extra, ensure_ascii=False),
                    now,
                    tid,
                ),
            )
            updated_ids.add(tid)

    conn.commit()
    return {"ok": True, "updated": len(updated_ids), "skipped": skipped}


# ---------------------------------------------------------------------------
# Wave C: Stratified A/B Testing, Cal.com Closed-Loop Attribution & RP100 ROI
# ---------------------------------------------------------------------------

_POSITIVE_AI_INTENTS = frozenset({"hot_positive", "demo_request", "pricing_question"})
_NEGATIVE_AI_INTENTS = frozenset({"not_interested", "noise"})
_WON_LEAD_STATUSES = frozenset({"won", "signed"})
_CALL_BOOKED_LEAD_STATUSES = frozenset(
    {"call_booked", "call_scheduled", "call scheduled", "call booked"}
)

_SPAM_OR_HOSTILE_MARKERS = (
    "stop spamming",
    "stop messaging",
    "don't message",
    "dont message",
    "do not message",
    "do not contact",
    "leave me alone",
    "remove me",
    "take me off",
    "fuck off",
    "reported as spam",
    "отстань",
    "не пишите",
    "в спам",
    "спам",
)
_SPAM_WORD_RE = re.compile(r"\b(?:spam|spamming|scam|scammer|block(?:ed|ing)?)\b", re.IGNORECASE)

_TRANSIENT_SEND_ERROR_RE = re.compile(
    r"(?:timeout|таймаут|floodwait|flood_wait|cooldown|rate.?limit|temporar|network|disconnect|lease)",
    re.IGNORECASE,
)
_JUNK_SEND_ERROR_RE = re.compile(
    r"(?:no user has|can't write|cant write|blocked_non_private|channel|broadcast|megagroup|"
    r"invalid|not found|deleted|bot|scam|fake|junk|hygiene|username_invalid|peer_id_invalid)",
    re.IGNORECASE,
)


def _try_ensure_funnel_columns(conn: sqlite3.Connection) -> None:
    try:
        ensure_funnel_columns(conn)
    except sqlite3.OperationalError:
        pass


def _is_negative_or_spam_reply(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return False
    if _is_negative_reply(low):
        return True
    if any(m in low for m in _SPAM_OR_HOSTILE_MARKERS):
        return True
    return bool(_SPAM_WORD_RE.search(low))


def _normalize_ab_variant(
    explicit_variant_key: str | None,
    extra: Mapping[str, Any] | None,
    step1_text: str | None,
) -> str | None:
    raw = str(explicit_variant_key or (extra or {}).get("variant_key") or "").strip().lower()
    if raw in ("a", "variant_a", "whale_mass", "vlad_softugc_v1", "sonnet5_vlad_v1"):
        return "A"
    if raw in ("b", "variant_b", "whale_egobreak", "dre_ghost", "dre_ghost_v1", "egobreak"):
        return "B"
    s1_low = str(step1_text or "").lower()
    if "most founders at your scale tell me" in s1_low or "is that where you're hitting it" in s1_low:
        return "B"
    if "softugc" in s1_low and ("183.5m" in s1_low or "1 500+" in s1_low or "demo reels" in s1_low):
        return "A"
    return None


def _two_proportion_z_test(x1: int, n1: int, x2: int, n2: int) -> tuple[float, float]:
    """Two-proportion z-test (p2 - p1) using pure stdlib math.erfc (zero scipy dep)."""
    if n1 <= 0 or n2 <= 0:
        return 0.0, 1.0
    c1 = max(0, min(int(x1), int(n1)))
    c2 = max(0, min(int(x2), int(n2)))
    p1 = c1 / n1
    p2 = c2 / n2
    pooled = (c1 + c2) / (n1 + n2)
    variance = pooled * (1.0 - pooled) * ((1.0 / n1) + (1.0 / n2))
    if variance <= 0.0:
        return 0.0, 1.0
    z_score = (p2 - p1) / math.sqrt(variance)
    p_value = math.erfc(abs(z_score) / math.sqrt(2.0))
    return z_score, min(1.0, max(0.0, p_value))


def _load_dialog_and_booking_indexes(conn: sqlite3.Connection) -> dict[str, Any]:
    dlg_cols = _table_columns(conn, "dialogs")
    has_ai_intent = "ai_intent" in dlg_cols
    has_read_outbox = "read_outbox_max_id" in dlg_cols

    calendar_lead_ids: set[int] = set()
    try:
        for crow in conn.execute(
            "SELECT DISTINCT lead_id FROM calendar_events WHERE lead_id IS NOT NULL AND COALESCE(status, 'scheduled') != 'cancelled'"
        ).fetchall():
            if crow["lead_id"] is not None:
                calendar_lead_ids.add(int(crow["lead_id"]))
    except sqlite3.OperationalError:
        pass

    call_booked_lead_ids: set[int] = set()
    try:
        for erow in conn.execute(
            "SELECT DISTINCT lead_id FROM lead_events WHERE lead_id IS NOT NULL AND event_type = 'call_booked'"
        ).fetchall():
            if erow["lead_id"] is not None:
                call_booked_lead_ids.add(int(erow["lead_id"]))
    except sqlite3.OperationalError:
        pass

    dialogs_by_id: dict[int, dict] = {}
    dialogs_by_lead_id: dict[int, list[dict]] = {}
    dialogs_by_peer_id: dict[int, list[dict]] = {}
    dialogs_by_uname: dict[str, list[dict]] = {}
    dialogs_by_phone: dict[str, list[dict]] = {}

    if dlg_cols:
        ai_col_sql = "ai_intent" if has_ai_intent else "NULL AS ai_intent"
        read_col_sql = "COALESCE(read_outbox_max_id, 0) AS read_outbox_max_id" if has_read_outbox else "0 AS read_outbox_max_id"
        for drow in conn.execute(
            f"""
            SELECT id, account_id, peer_id, username, phone, lead_id,
                   last_from_peer, last_message_at, last_message_preview,
                   {read_col_sql}, {ai_col_sql}
            FROM dialogs
            WHERE peer_type = 'user'
            ORDER BY last_message_at DESC, id DESC
            """
        ).fetchall():
            dd = as_dict(drow)
            did = _safe_int(dd.get("id"))
            if did <= 0:
                continue
            dialogs_by_id[did] = dd
            lead_val = _safe_int(dd.get("lead_id"))
            if lead_val > 0:
                dialogs_by_lead_id.setdefault(lead_val, []).append(dd)
            peer_val = _safe_int(dd.get("peer_id"))
            if peer_val > 0:
                dialogs_by_peer_id.setdefault(peer_val, []).append(dd)
            un = _clean_username(dd.get("username")).lower()
            if un:
                dialogs_by_uname.setdefault(un, []).append(dd)
            ph_str = str(dd.get("phone") or "").strip()
            if ph_str:
                dialogs_by_phone.setdefault(ph_str, []).append(dd)
            ph15 = _norm_phone_15(dd.get("phone"))
            if ph15 and ph15 != ph_str:
                dialogs_by_phone.setdefault(ph15, []).append(dd)

    msg_stats_by_dlg: dict[int, dict] = {}
    if dialogs_by_id:
        for mrow in conn.execute(
            """
            SELECT dialog_id, direction, telegram_message_id, text, sent_at
            FROM messages
            ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') ASC, id ASC
            """
        ).fetchall():
            did = _safe_int(mrow["dialog_id"])
            if did <= 0 or did not in dialogs_by_id:
                continue
            st = msg_stats_by_dlg.get(did)
            if st is None:
                st = {
                    "first_out_at": None,
                    "last_out_at": None,
                    "last_out_msg_id": 0,
                    "last_out_text": None,
                    "last_in_at": None,
                    "last_in_text": None,
                    "last_in_after_out_text": None,
                    "has_in": False,
                    "has_in_after_out": False,
                }
                msg_stats_by_dlg[did] = st
            direction = mrow["direction"]
            sent_at = _norm_ts(mrow["sent_at"])
            txt = str(mrow["text"] or "").strip()
            tg_mid = _safe_int(mrow["telegram_message_id"])
            if direction == "out":
                if st["first_out_at"] is None or (sent_at and sent_at < st["first_out_at"]):
                    st["first_out_at"] = sent_at
                st["last_out_at"] = sent_at
                if tg_mid > st["last_out_msg_id"]:
                    st["last_out_msg_id"] = tg_mid
                if txt:
                    st["last_out_text"] = txt
            elif direction == "in":
                st["has_in"] = True
                if sent_at and (not st["last_in_at"] or sent_at >= st["last_in_at"]):
                    st["last_in_at"] = sent_at
                if txt:
                    st["last_in_text"] = txt
                if st["first_out_at"] is not None and sent_at and sent_at >= st["first_out_at"]:
                    st["has_in_after_out"] = True
                    if txt:
                        st["last_in_after_out_text"] = txt

    return {
        "dialogs_by_id": dialogs_by_id,
        "dialogs_by_lead_id": dialogs_by_lead_id,
        "dialogs_by_peer_id": dialogs_by_peer_id,
        "dialogs_by_uname": dialogs_by_uname,
        "dialogs_by_phone": dialogs_by_phone,
        "msg_stats_by_dlg": msg_stats_by_dlg,
        "calendar_lead_ids": calendar_lead_ids,
        "call_booked_lead_ids": call_booked_lead_ids,
    }


def _evaluate_recipient_outcome(
    rd: Mapping[str, Any],
    *,
    camp_account_id: int | None,
    indexes: Mapping[str, Any],
) -> dict[str, Any]:
    extra = _parse_extra(rd.get("extra_json"))
    username = _clean_username(rd.get("username"))
    pref_acc = rd.get("sent_account_id") or rd.get("assigned_account_id") or camp_account_id

    dialogs_by_id = indexes["dialogs_by_id"]
    candidate_dlgs: list[dict] = []
    seen_dids: set[int] = set()

    def _add_dlgs(items: list[dict] | None) -> None:
        if not items:
            return
        for item in items:
            did = int(item["id"])
            if did not in seen_dids:
                seen_dids.add(did)
                candidate_dlgs.append(item)

    if rd.get("lead_dialog_id") and int(rd["lead_dialog_id"]) in dialogs_by_id:
        _add_dlgs([dialogs_by_id[int(rd["lead_dialog_id"])]])
    if rd.get("lead_id") is not None:
        _add_dlgs(indexes["dialogs_by_lead_id"].get(int(rd["lead_id"])))
    if rd.get("telegram_user_id") is not None:
        tid_int = int(rd["telegram_user_id"])
        if tid_int > 0 and not (900000 <= tid_int <= 999999):
            _add_dlgs(indexes["dialogs_by_peer_id"].get(tid_int))
    if username:
        _add_dlgs(indexes["dialogs_by_uname"].get(username.lower()))
    if rd.get("phone"):
        _add_dlgs(indexes["dialogs_by_phone"].get(str(rd["phone"]).strip()))
        r_ph15 = _norm_phone_15(rd.get("phone"))
        if r_ph15:
            _add_dlgs(indexes["dialogs_by_phone"].get(r_ph15))

    if pref_acc is not None and len(candidate_dlgs) > 1:
        pref_int = _safe_int(pref_acc)
        candidate_dlgs.sort(key=lambda d: 0 if _safe_int(d.get("account_id")) == pref_int else 1)

    current_step = _safe_int(rd.get("current_step"))
    rec_status = str(rd.get("status") or "pending").strip().lower()
    last_sent_at = rd.get("last_sent_at")
    ref_sent_norm = _norm_ts(last_sent_at)
    err_txt = str(rd.get("error_text") or "").strip()
    is_hygiene_v11 = err_txt in _HYGIENE_V11_ERRORS

    has_sent_meta = is_recipient_contacted_outreach(rec_status, current_step, last_sent_at, err_txt)
    is_contacted_completed_or_failed = has_sent_meta and rec_status in ("completed", "failed")

    dialog_read_confirmed = False
    has_msg_reply = False
    last_inbound_text = ""
    last_out_text_from_dlg = ""
    ai_intent = ""
    msg_stats_by_dlg = indexes["msg_stats_by_dlg"]

    if not is_hygiene_v11:
        for dlg in candidate_dlgs:
            did = _safe_int(dlg.get("id"))
            if did <= 0:
                continue
            dlg_intent = str(dlg.get("ai_intent") or "").strip().lower()
            if dlg_intent and not ai_intent:
                ai_intent = dlg_intent
            r_max = _safe_int(dlg.get("read_outbox_max_id"))
            mst = msg_stats_by_dlg.get(did)
            dlg_last_at_norm = _norm_ts(dlg.get("last_message_at"))
            if mst:
                if mst["last_out_text"] and not last_out_text_from_dlg:
                    last_out_text_from_dlg = mst["last_out_text"]
                last_out_mid = _safe_int(mst["last_out_msg_id"])
                if r_max > 0 and last_out_mid > 0 and r_max >= last_out_mid:
                    dialog_read_confirmed = True
                if mst["has_in_after_out"]:
                    has_msg_reply = True
                    if mst["last_in_after_out_text"] and not last_inbound_text:
                        last_inbound_text = mst["last_in_after_out_text"]
                elif has_sent_meta and mst["has_in"]:
                    last_in_at = str(mst.get("last_in_at") or "")
                    if is_contacted_completed_or_failed or (
                        mst["first_out_at"] is None
                        and ((not ref_sent_norm) or (last_in_at and last_in_at >= ref_sent_norm))
                    ):
                        has_msg_reply = True
                        if mst["last_in_text"] and not last_inbound_text:
                            last_inbound_text = mst["last_in_text"]
            if int(dlg.get("last_from_peer") or 0) == 1 and (
                is_contacted_completed_or_failed
                or (
                    has_sent_meta
                    and (
                        not ref_sent_norm
                        or not dlg_last_at_norm
                        or dlg_last_at_norm >= ref_sent_norm
                    )
                )
            ):
                has_msg_reply = True
                prev_txt = str(dlg.get("last_message_preview") or "").strip()
                if prev_txt and not last_inbound_text:
                    last_inbound_text = prev_txt

    if not ai_intent:
        ai_intent = str(extra.get("ai_intent") or "").strip().lower()
    if not last_inbound_text:
        last_inbound_text = _first_nonempty(extra.get("all_in_texts"), extra.get("first_in_text"))

    is_sent = False if is_hygiene_v11 else (has_sent_meta or bool(last_out_text_from_dlg))
    has_reply = (not is_hygiene_v11) and (
        rec_status == "replied"
        or has_msg_reply
        or (is_sent and ai_intent in (_POSITIVE_AI_INTENTS | _NEGATIVE_AI_INTENTS))
    )

    lead_stage_low = str(rd.get("lead_status") or "").strip().lower()
    lead_at_low = str(rd.get("lead_airtable_status") or "").strip().lower()
    lead_id_val = int(rd["lead_id"]) if rd.get("lead_id") is not None else None
    is_won = (lead_stage_low in _WON_LEAD_STATUSES) or (lead_at_low == "signed")
    has_call_booked = (
        lead_stage_low in _CALL_BOOKED_LEAD_STATUSES
        or (lead_id_val is not None and lead_id_val in indexes["calendar_lead_ids"])
        or (lead_id_val is not None and lead_id_val in indexes["call_booked_lead_ids"])
    )

    is_disqualified = (
        lead_stage_low in UNQUALIFIED_STATUS_ALIASES
        or lead_at_low in UNQUALIFIED_STATUS_ALIASES
    )
    is_negative = (
        is_disqualified
        or (lead_stage_low in _DISQUALIFIED_OR_LOST_STAGES)
        or (lead_at_low in _DISQUALIFIED_OR_LOST_STAGES)
        or (ai_intent in _NEGATIVE_AI_INTENTS)
        or _is_negative_or_spam_reply(last_inbound_text)
    )
    if is_disqualified and not is_won:
        is_positive = False
    elif is_negative and not (is_won or has_call_booked):
        is_positive = False
    else:
        is_positive = (
            is_won
            or has_call_booked
            or (lead_stage_low in _POSITIVE_LEAD_STAGES)
            or (ai_intent in _POSITIVE_AI_INTENTS)
            or (has_reply and _has_positive_reply_signal(last_inbound_text))
        )

    read_at_val = rd.get("read_at")
    is_read = bool(is_sent) and (
        bool(read_at_val)
        or has_reply
        or is_positive
        or dialog_read_confirmed
        or (extra.get("last_out_read") is True)
    )

    eff_acc_id = _safe_int(pref_acc) or None
    is_bot_target = bool(username) and len(username) >= 5 and username.lower().endswith("bot")
    is_junk_failed = (
        rec_status == "failed"
        and not is_sent
        and bool(err_txt)
        and not _TRANSIENT_SEND_ERROR_RE.search(err_txt)
        and (bool(_JUNK_SEND_ERROR_RE.search(err_txt)) or is_bot_target)
    )
    is_junk_row = (
        is_hygiene_v11
        or is_disqualified
        or is_junk_failed
        or (is_bot_target and not is_positive)
        or (extra.get("is_junk") is True)
        or (ai_intent == "noise")
        or (has_reply and _is_negative_or_spam_reply(last_inbound_text) and not is_positive)
    )

    return {
        "extra": extra,
        "username": username,
        "account_id": eff_acc_id,
        "lead_id": lead_id_val,
        "is_hygiene_v11": is_hygiene_v11,
        "is_sent": is_sent,
        "is_read": is_read,
        "has_reply": has_reply,
        "is_negative": is_negative,
        "is_positive": is_positive,
        "has_call_booked": has_call_booked,
        "is_won": is_won,
        "is_junk": is_junk_row,
        "ai_intent": ai_intent,
        "last_inbound_text": last_inbound_text,
        "last_out_text": last_out_text_from_dlg,
    }


def compute_stratified_ab_report(
    conn: sqlite3.Connection,
    campaign_id: int | None = None,
    *,
    min_read_per_variant: int = 100,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Compute stratified Variant A vs Variant B A/B stats with pure-stdlib z-test & balance check."""
    _try_ensure_funnel_columns(conn)
    indexes = _load_dialog_and_booking_indexes(conn)

    all_camp_rows = conn.execute(
        "SELECT id, name, account_id, leadgen_sources_json FROM campaigns ORDER BY id DESC"
    ).fetchall()
    camp_by_id: dict[int, dict] = {}
    selected_cids: list[int] = []
    for row in all_camp_rows:
        cd = as_dict(row)
        cid = int(cd["id"])
        camp_by_id[cid] = cd
        if campaign_id is not None:
            if cid == int(campaign_id):
                selected_cids.append(cid)
        elif not is_vacancy_campaign_meta(cd.get("name"), cd.get("leadgen_sources_json")):
            selected_cids.append(cid)

    rec_rows = []
    if selected_cids:
        ph = ",".join("?" for _ in selected_cids)
        rec_rows = conn.execute(
            f"""
            SELECT cr.*,
                   l.status AS lead_status,
                   l.airtable_status AS lead_airtable_status,
                   l.dialog_id AS lead_dialog_id
            FROM campaign_recipients cr
            LEFT JOIN leads l ON l.id = cr.lead_id
            WHERE cr.campaign_id IN ({ph})
            ORDER BY cr.id ASC
            """,
            selected_cids,
        ).fetchall()

    variant_labels = {
        "A": "Variant A (SoftUGC Pitch)",
        "B": "Variant B (@Dre_Ghost_ Ego Break)",
    }
    stats: dict[str, dict[str, int]] = {
        "A": {"sent": 0, "read": 0, "raw_replies": 0, "positive_replies": 0},
        "B": {"sent": 0, "read": 0, "raw_replies": 0, "positive_replies": 0},
    }
    per_acc: dict[int, dict[str, int]] = {}
    unassigned_count = 0

    for row in rec_rows:
        rd = as_dict(row)
        cid = int(rd["campaign_id"])
        camp_acc = camp_by_id.get(cid, {}).get("account_id")
        outcome = _evaluate_recipient_outcome(rd, camp_account_id=camp_acc, indexes=indexes)
        if outcome["is_hygiene_v11"] or not outcome["is_sent"]:
            continue

        step1_eff = _first_nonempty(rd.get("step1_text"), outcome["last_out_text"])
        vkey = _normalize_ab_variant(rd.get("variant_key"), outcome["extra"], step1_eff)
        if vkey not in ("A", "B"):
            unassigned_count += 1
            continue

        bucket = stats[vkey]
        bucket["sent"] += 1
        if outcome["is_read"]:
            bucket["read"] += 1
        if outcome["has_reply"]:
            bucket["raw_replies"] += 1
        if outcome["is_positive"]:
            bucket["positive_replies"] += 1

        acc_key = int(outcome["account_id"] or 0)
        ab = per_acc.get(acc_key)
        if ab is None:
            ab = {
                "sent_A": 0,
                "sent_B": 0,
                "read_A": 0,
                "read_B": 0,
                "positive_A": 0,
                "positive_B": 0,
            }
            per_acc[acc_key] = ab
        ab[f"sent_{vkey}"] += 1
        if outcome["is_read"]:
            ab[f"read_{vkey}"] += 1
        if outcome["is_positive"]:
            ab[f"positive_{vkey}"] += 1

    variants_out: dict[str, dict[str, Any]] = {}
    for vk in ("A", "B"):
        s = stats[vk]
        variants_out[vk] = {
            "variant_key": vk,
            "label": variant_labels[vk],
            "sent": s["sent"],
            "read": s["read"],
            "raw_replies": s["raw_replies"],
            "positive_replies": s["positive_replies"],
            "read_rate_pct": _pct(s["read"], s["sent"]),
            "raw_reply_rate_pct": _pct(s["raw_replies"], s["sent"]),
            "positive_reply_rate_pct": _pct(s["positive_replies"], s["sent"]),
            "read_to_positive_pct": _pct(s["positive_replies"], s["read"]),
        }

    read_a = stats["A"]["read"]
    read_b = stats["B"]["read"]
    pos_a = stats["A"]["positive_replies"]
    pos_b = stats["B"]["positive_replies"]
    z_score, p_value = _two_proportion_z_test(pos_a, read_a, pos_b, read_b)
    p_a = (pos_a / read_a) if read_a > 0 else 0.0
    p_b = (pos_b / read_b) if read_b > 0 else 0.0

    min_req = max(1, int(min_read_per_variant))
    if read_a < min_req or read_b < min_req:
        winner_status = "insufficient_sample"
        is_significant = False
    elif p_value < alpha:
        winner_status = "winner_B" if p_b > p_a else "winner_A"
        is_significant = True
    else:
        winner_status = "no_sig_diff"
        is_significant = False

    per_account_rows: list[dict[str, Any]] = []
    imbalanced_ids: list[int] = []
    max_imbalance_pct = 0.0
    for acc_id in sorted(per_acc.keys()):
        ab = per_acc[acc_id]
        total_acc = ab["sent_A"] + ab["sent_B"]
        imbalance_pct = round((abs(ab["sent_A"] - ab["sent_B"]) / total_acc) * 100.0, 1) if total_acc > 0 else 0.0
        if imbalance_pct > max_imbalance_pct:
            max_imbalance_pct = imbalance_pct
        is_acc_balanced = (total_acc < 4) or (abs(ab["sent_A"] - ab["sent_B"]) <= max(2, int(round(0.20 * total_acc))))
        if not is_acc_balanced and acc_id > 0:
            imbalanced_ids.append(acc_id)
        per_account_rows.append(
            {
                "account_id": acc_id if acc_id > 0 else None,
                "sent_A": ab["sent_A"],
                "sent_B": ab["sent_B"],
                "read_A": ab["read_A"],
                "read_B": ab["read_B"],
                "positive_A": ab["positive_A"],
                "positive_B": ab["positive_B"],
                "share_A_pct": _pct(ab["sent_A"], total_acc),
                "share_B_pct": _pct(ab["sent_B"], total_acc),
                "imbalance_pct": imbalance_pct,
                "is_balanced": is_acc_balanced,
            }
        )

    overall_balanced = all(row["is_balanced"] for row in per_account_rows) if per_account_rows else True

    return {
        "campaign_id": campaign_id,
        "min_read_per_variant": min_req,
        "alpha": alpha,
        "variants": variants_out,
        "z_score": round(z_score, 4),
        "p_value": round(p_value, 6),
        "is_significant": is_significant,
        "winner_status": winner_status,
        "abs_diff_pp": round((p_b - p_a) * 100.0, 2),
        "unassigned_count": unassigned_count,
        "stratification": {
            "is_balanced": overall_balanced,
            "max_imbalance_pct": max_imbalance_pct,
            "accounts_checked": len(per_account_rows),
            "imbalanced_account_ids": imbalanced_ids,
            "per_account": per_account_rows,
        },
    }


def _unwrap_response_value(raw: Any) -> str:
    if isinstance(raw, Mapping):
        return str(raw.get("value") or raw.get("label") or "").strip()
    if isinstance(raw, list):
        for item in raw:
            val = _unwrap_response_value(item)
            if val:
                return val
        return ""
    return str(raw or "").strip()


def _parse_lead_id_candidate(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = _unwrap_response_value(raw)
    if not text:
        return None
    m = re.fullmatch(r"(?:lead[_\-:]?)?(\d+)", text.strip(), re.I)
    if not m:
        return None
    val = int(m.group(1))
    return val if val > 0 else None


def _extract_calcom_identifiers(payload: Mapping[str, Any]) -> dict[str, Any]:
    nested = payload.get("payload")
    data: Mapping[str, Any] = nested if isinstance(nested, Mapping) else payload
    meta = data.get("metadata") if isinstance(data.get("metadata"), Mapping) else {}
    responses = data.get("responses") if isinstance(data.get("responses"), Mapping) else {}
    utm = data.get("utm") if isinstance(data.get("utm"), Mapping) else {}
    tracking = data.get("tracking") if isinstance(data.get("tracking"), Mapping) else {}

    lead_id: int | None = None
    for cand in (
        data.get("lead_id"),
        payload.get("lead_id"),
        data.get("utm_lead_id"),
        payload.get("utm_lead_id"),
        meta.get("lead_id"),
        meta.get("utm_lead_id"),
        meta.get("utm_content"),
        responses.get("lead_id"),
        utm.get("lead_id"),
        utm.get("utm_lead_id"),
        utm.get("utm_content"),
        tracking.get("lead_id"),
        data.get("utm_content"),
    ):
        parsed_lid = _parse_lead_id_candidate(cand)
        if parsed_lid is not None:
            lead_id = parsed_lid
            break

    if lead_id is None:
        for url_cand in (data.get("bookingUrl"), data.get("url"), meta.get("referrer"), meta.get("booking_url")):
            url_str = str(url_cand or "").strip()
            if not url_str or "?" not in url_str:
                continue
            qs = parse_qs(urlparse(url_str).query)
            for qk in ("lead_id", "utm_lead_id", "utm_content"):
                if qk in qs and qs[qk]:
                    parsed_lid = _parse_lead_id_candidate(qs[qk][0])
                    if parsed_lid is not None:
                        lead_id = parsed_lid
                        break
            if lead_id is not None:
                break

    emails: list[str] = []
    seen_emails: set[str] = set()

    def _add_email(val: Any) -> None:
        s = _unwrap_response_value(val).strip().lower()
        if s and "@" in s and s not in seen_emails:
            seen_emails.add(s)
            emails.append(s)

    _add_email(data.get("email"))
    _add_email(payload.get("email"))
    if isinstance(data.get("attendee"), Mapping):
        _add_email(data["attendee"].get("email"))
    attendees = data.get("attendees")
    if isinstance(attendees, list):
        for att in attendees:
            if isinstance(att, Mapping):
                _add_email(att.get("email"))
    _add_email(responses.get("email"))
    _add_email(meta.get("email"))

    usernames: list[str] = []
    seen_unames: set[str] = set()

    def _add_username(val: Any) -> None:
        raw_u = _unwrap_response_value(val)
        clean_u = _clean_username(raw_u).lower()
        if clean_u and clean_u not in seen_unames:
            seen_unames.add(clean_u)
            usernames.append(clean_u)

    for cand in (
        data.get("username"),
        data.get("telegram_username"),
        data.get("tg_username"),
        payload.get("username"),
        payload.get("telegram_username"),
        meta.get("username"),
        meta.get("telegram"),
        meta.get("tg_username"),
        meta.get("tg"),
        responses.get("username"),
        responses.get("telegram"),
        responses.get("telegram_handle"),
        responses.get("tg"),
    ):
        _add_username(cand)

    booking_uid = str(
        data.get("uid") or data.get("bookingUid") or data.get("bookingId") or data.get("id") or ""
    ).strip()
    trigger_event = str(payload.get("triggerEvent") or data.get("triggerEvent") or "BOOKING_CREATED").strip().upper()
    event_title = str(data.get("title") or data.get("eventTitle") or "Cal.com call booked").strip()
    start_time = str(data.get("startTime") or data.get("start_at") or "").strip()
    end_time = str(data.get("endTime") or data.get("end_at") or "").strip()
    meet_link = str(
        data.get("videoCallUrl")
        or (meta.get("videoCallUrl") if isinstance(meta, Mapping) else "")
        or data.get("meet_link")
        or ""
    ).strip()

    return {
        "lead_id": lead_id,
        "emails": emails,
        "usernames": usernames,
        "booking_uid": booking_uid,
        "trigger_event": trigger_event,
        "event_title": event_title,
        "start_time": start_time,
        "end_time": end_time,
        "meet_link": meet_link,
    }


def record_calcom_booking(
    conn: sqlite3.Connection,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Match a Cal.com booking webhook to a lead (lead_id/email/username), set call_booked (never downgrading won), and log lead_events."""
    if not isinstance(payload, Mapping):
        return {
            "ok": False,
            "matched": False,
            "lead_id": None,
            "matched_by": None,
            "status": None,
            "status_updated": False,
            "event_logged": False,
            "reason": "invalid_payload",
        }

    info = _extract_calcom_identifiers(payload)
    lead_row = None
    matched_by: str | None = None

    if info["lead_id"] is not None:
        lead_row = conn.execute(
            "SELECT id, status, name, company, username, email, lead_source FROM leads WHERE id = ?",
            (int(info["lead_id"]),),
        ).fetchone()
        if lead_row is not None:
            matched_by = "lead_id"

    if lead_row is None:
        for email in info["emails"]:
            lead_row = conn.execute(
                "SELECT id, status, name, company, username, email, lead_source FROM leads WHERE lower(trim(COALESCE(email, ''))) = ? ORDER BY id DESC LIMIT 1",
                (email,),
            ).fetchone()
            if lead_row is not None:
                matched_by = "email"
                break

    if lead_row is None:
        for uname in info["usernames"]:
            lead_row = conn.execute(
                "SELECT id, status, name, company, username, email, lead_source FROM leads WHERE lower(ltrim(trim(COALESCE(username, '')), '@')) = ? ORDER BY id DESC LIMIT 1",
                (uname,),
            ).fetchone()
            if lead_row is not None:
                matched_by = "username"
                break

    if lead_row is None and info["usernames"]:
        for uname in info["usernames"]:
            rec_row = conn.execute(
                "SELECT lead_id FROM campaign_recipients WHERE lead_id IS NOT NULL AND lower(ltrim(trim(COALESCE(username, '')), '@')) = ? ORDER BY id DESC LIMIT 1",
                (uname,),
            ).fetchone()
            if rec_row is not None and rec_row["lead_id"] is not None:
                lead_row = conn.execute(
                    "SELECT id, status, name, company, username, email, lead_source FROM leads WHERE id = ?",
                    (int(rec_row["lead_id"]),),
                ).fetchone()
                if lead_row is not None:
                    matched_by = "username"
                    break

    if lead_row is None:
        return {
            "ok": False,
            "matched": False,
            "lead_id": None,
            "matched_by": None,
            "status": None,
            "status_updated": False,
            "event_logged": False,
            "booking_uid": info["booking_uid"],
            "reason": "lead_not_found",
        }

    lead_dict = as_dict(lead_row)
    lid = int(lead_dict["id"])
    cur_status = str(lead_dict.get("status") or "new").strip().lower()
    now = utc_now()

    is_cancelled = "CANCEL" in info["trigger_event"]
    if is_cancelled:
        new_status = cur_status
        status_updated = False
        event_type = "call_cancelled"
    elif cur_status in _WON_LEAD_STATUSES:
        new_status = cur_status
        status_updated = False
        event_type = "call_booked"
    else:
        new_status = "call_booked"
        status_updated = cur_status != "call_booked"
        event_type = "call_booked"
        if status_updated:
            conn.execute(
                "UPDATE leads SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, now, lid),
            )

    from app.events import ensure_events_table

    ensure_events_table(conn)

    is_duplicate = False
    event_id: int | None = None
    booking_uid = info["booking_uid"]
    if booking_uid:
        existing_events = conn.execute(
            "SELECT id, meta_json FROM lead_events WHERE lead_id = ? AND event_type = ? ORDER BY id DESC LIMIT 20",
            (lid, event_type),
        ).fetchall()
        for ev in existing_events:
            ev_meta = _parse_extra(ev["meta_json"])
            if str(ev_meta.get("booking_uid") or "").strip() == booking_uid:
                is_duplicate = True
                event_id = int(ev["id"])
                break

    event_logged = False
    if not is_duplicate:
        event_meta = {
            "source": "calcom",
            "trigger_event": info["trigger_event"],
            "booking_uid": booking_uid,
            "start_time": info["start_time"],
            "end_time": info["end_time"],
            "meet_link": info["meet_link"],
            "attendee_email": info["emails"][0] if info["emails"] else "",
            "matched_by": matched_by,
            "previous_status": cur_status,
            "new_status": new_status,
        }
        cur = conn.execute(
            """
            INSERT INTO lead_events (lead_id, event_type, title, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                lid,
                event_type,
                info["event_title"] or "Cal.com call booked",
                json.dumps(event_meta, ensure_ascii=False),
                now,
            ),
        )
        event_id = int(cur.lastrowid)
        event_logged = True

    if not is_cancelled and info["start_time"]:
        try:
            cal_cols = _table_columns(conn, "calendar_events")
            if cal_cols:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO calendar_events (
                        title, event_type, start_at, end_at, all_day, lead_id,
                        meet_link, status, source, external_id, created_at, updated_at
                    ) VALUES (?, 'call', ?, ?, 0, ?, ?, 'scheduled', 'calcom', ?, ?, ?)
                    """,
                    (
                        info["event_title"] or "Cal.com call",
                        _norm_ts(info["start_time"]),
                        _norm_ts(info["end_time"]) if info["end_time"] else None,
                        lid,
                        info["meet_link"] or None,
                        booking_uid or f"calcom:{lid}:{_norm_ts(info['start_time'])}",
                        now,
                        now,
                    ),
                )
        except sqlite3.OperationalError:
            pass

    global_stop_res: dict[str, Any] | None = None
    if not is_cancelled and not is_duplicate:
        from app.outreach import global_stop_all_channels_for_lead

        global_stop_res = global_stop_all_channels_for_lead(
            conn,
            lid,
            reason="call_booked",
            source_channel="calcom",
            extra_meta={
                "booking_uid": booking_uid or None,
                "trigger_event": info["trigger_event"],
            },
        )

    conn.commit()
    return {
        "ok": True,
        "matched": True,
        "lead_id": lid,
        "matched_by": matched_by,
        "previous_status": cur_status,
        "status": new_status,
        "status_updated": status_updated,
        "event_type": event_type,
        "event_logged": event_logged,
        "event_id": event_id,
        "booking_uid": booking_uid,
        "duplicate": is_duplicate,
        "global_stop_triggered": bool(global_stop_res and global_stop_res.get("ok")),
        "global_stop": global_stop_res,
    }


def _extract_won_revenue_usd(
    lead_amount: Any,
    lead_monthly_value: Any,
    extra: Mapping[str, Any] | None = None,
) -> float:
    for cand in (
        lead_amount,
        lead_monthly_value,
        (extra or {}).get("won_revenue_usd"),
        (extra or {}).get("deal_value_usd"),
        (extra or {}).get("revenue_usd"),
    ):
        if cand is None or isinstance(cand, bool):
            continue
        try:
            val = float(cand)
            if val > 0:
                return val
        except (TypeError, ValueError):
            continue
    return 0.0


def _recommend_source_weight(
    *,
    total_candidates: int,
    contacted: int,
    positive_replies: int,
    calls_booked: int,
    won_count: int,
    won_revenue_usd: float,
    rp100_usd: float,
    junk_rate_pct: float,
    median_positive_rp100: float,
    positive_rp100_source_count: int,
) -> tuple[float, str]:
    pos_rate = (positive_replies / contacted * 100.0) if contacted > 0 else 0.0

    # 1. Quarantine (0.25x): 0 positive / 0 calls / 0 won with high junk rate on >= 10 candidates
    if (
        positive_replies == 0
        and calls_booked == 0
        and won_count == 0
        and total_candidates >= 10
        and (
            junk_rate_pct >= 30.0
            or (contacted >= 20 and junk_rate_pct >= 20.0)
            or junk_rate_pct >= 40.0
        )
    ):
        return 0.25, "quarantine"

    # 2. Deprioritize (0.5x): zero traction after meaningful volume
    if positive_replies == 0 and calls_booked == 0 and won_count == 0 and contacted >= 25:
        return 0.5, "deprioritize"

    # 3. High-RP100 top boost (2.0x)
    if (
        won_revenue_usd > 0.0
        and contacted >= 5
        and junk_rate_pct < 30.0
        and (
            rp100_usd >= 5000.0
            or (
                positive_rp100_source_count >= 2
                and median_positive_rp100 > 0.0
                and rp100_usd >= 1.5 * median_positive_rp100
                and rp100_usd >= 1000.0
            )
        )
    ):
        return 2.0, "boost_high"

    # 4. Solid positive RP100 or proven call velocity boost (1.5x)
    if (
        (won_revenue_usd > 0.0 and rp100_usd > 0.0 and junk_rate_pct < 35.0)
        or (calls_booked >= 2 and pos_rate >= 8.0 and junk_rate_pct < 25.0)
    ):
        return 1.5, "boost"

    return 1.0, "hold"


def compute_rp100_and_source_weights(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
) -> dict[str, Any]:
    """Compute per-lead_source closed-loop funnel, RP100 (won_revenue_usd * 100 / contacted), junk rate & quota weights."""
    _try_ensure_funnel_columns(conn)
    indexes = _load_dialog_and_booking_indexes(conn)

    safe_days = max(1, min(int(days or 30), 3650))
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=safe_days)
    cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%S")
    cutoff_date = cutoff_dt.strftime("%Y-%m-%d")

    lead_cols = _table_columns(conn, "leads")
    has_amount = "amount" in lead_cols
    has_monthly_value = "monthly_value" in lead_cols
    amount_sql = "COALESCE(l.amount, 0) AS lead_amount" if has_amount else "0 AS lead_amount"
    mval_sql = "COALESCE(l.monthly_value, 0) AS lead_monthly_value" if has_monthly_value else "0 AS lead_monthly_value"

    all_camp_rows = conn.execute(
        "SELECT id, name, account_id, leadgen_sources_json FROM campaigns"
    ).fetchall()
    camp_by_id: dict[int, dict] = {}
    b2b_cids: list[int] = []
    for row in all_camp_rows:
        cd = as_dict(row)
        cid = int(cd["id"])
        camp_by_id[cid] = cd
        if not is_vacancy_campaign_meta(cd.get("name"), cd.get("leadgen_sources_json")):
            b2b_cids.append(cid)

    rec_rows = []
    if b2b_cids:
        ph = ",".join("?" for _ in b2b_cids)
        rec_rows = conn.execute(
            f"""
            SELECT cr.*,
                   l.status AS lead_status,
                   l.airtable_status AS lead_airtable_status,
                   l.lead_source AS lead_source_col,
                   l.dialog_id AS lead_dialog_id,
                   {amount_sql},
                   {mval_sql}
            FROM campaign_recipients cr
            LEFT JOIN leads l ON l.id = cr.lead_id
            WHERE cr.campaign_id IN ({ph})
            ORDER BY cr.id ASC
            """,
            b2b_cids,
        ).fetchall()

    source_buckets: dict[str, dict[str, Any]] = {}

    def _bucket(src_name: str) -> dict[str, Any]:
        b = source_buckets.get(src_name)
        if b is None:
            b = {
                "lead_source": src_name,
                "total_candidates": 0,
                "contacted": 0,
                "read": 0,
                "positive_replies": 0,
                "calls_booked": 0,
                "won_count": 0,
                "won_revenue_usd": 0.0,
                "junk_count": 0,
                "_booked_keys": set(),
                "_won_keys": set(),
            }
            source_buckets[src_name] = b
        return b

    seen_lead_ids: set[int] = set()
    for row in rec_rows:
        rd = as_dict(row)
        ref_ts = _norm_ts(rd.get("last_sent_at") or rd.get("updated_at") or rd.get("created_at"))
        added_d = str(rd.get("added_date") or "")[:10]
        if ref_ts and ref_ts < cutoff_iso:
            if not (added_d and added_d >= cutoff_date):
                continue
        elif not ref_ts and added_d and added_d < cutoff_date:
            continue

        cid = int(rd["campaign_id"])
        camp_acc = camp_by_id.get(cid, {}).get("account_id")
        outcome = _evaluate_recipient_outcome(rd, camp_account_id=camp_acc, indexes=indexes)
        if outcome["is_hygiene_v11"]:
            continue

        extra = outcome["extra"]
        src_name = _first_nonempty(
            rd.get("lead_source_col"),
            extra.get("lead_source"),
            extra.get("source"),
            extra.get("Источник"),
        ) or "unknown"
        b = _bucket(src_name)
        b["total_candidates"] += 1

        lid = outcome["lead_id"]
        dedup_key = f"lead:{lid}" if lid is not None else f"rec:{int(rd['id'])}"
        if lid is not None:
            seen_lead_ids.add(lid)

        if outcome["is_sent"]:
            b["contacted"] += 1
        if outcome["is_read"]:
            b["read"] += 1
        if outcome["is_positive"]:
            b["positive_replies"] += 1
        if outcome["is_junk"]:
            b["junk_count"] += 1
        if outcome["has_call_booked"] and dedup_key not in b["_booked_keys"]:
            b["_booked_keys"].add(dedup_key)
            b["calls_booked"] += 1
        if outcome["is_won"] and dedup_key not in b["_won_keys"]:
            b["_won_keys"].add(dedup_key)
            b["won_count"] += 1
            b["won_revenue_usd"] += _extract_won_revenue_usd(
                rd.get("lead_amount"),
                rd.get("lead_monthly_value"),
                extra,
            )

    # Also attribute standalone won/booked leads with explicit lead_source not already in campaign_recipients
    standalone_amount_sql = "COALESCE(amount, 0) AS lead_amount" if has_amount else "0 AS lead_amount"
    standalone_mval_sql = "COALESCE(monthly_value, 0) AS lead_monthly_value" if has_monthly_value else "0 AS lead_monthly_value"
    for lrow in conn.execute(
        f"""
        SELECT id, status, lead_source, updated_at, created_at,
               {standalone_amount_sql}, {standalone_mval_sql}
        FROM leads
        WHERE lead_source IS NOT NULL AND trim(lead_source) != ''
        """
    ).fetchall():
        ld = as_dict(lrow)
        lid = int(ld["id"])
        if lid in seen_lead_ids:
            continue
        ts_val = _norm_ts(ld.get("updated_at") or ld.get("created_at"))
        if ts_val and ts_val < cutoff_iso:
            continue
        st_low = str(ld.get("status") or "").strip().lower()
        is_won = st_low in _WON_LEAD_STATUSES
        has_booked = (
            st_low in _CALL_BOOKED_LEAD_STATUSES
            or lid in indexes["calendar_lead_ids"]
            or lid in indexes["call_booked_lead_ids"]
        )
        if not (is_won or has_booked):
            continue
        src_name = str(ld["lead_source"]).strip()
        b = _bucket(src_name)
        key = f"lead:{lid}"
        if has_booked and key not in b["_booked_keys"]:
            b["_booked_keys"].add(key)
            b["calls_booked"] += 1
        if is_won and key not in b["_won_keys"]:
            b["_won_keys"].add(key)
            b["won_count"] += 1
            b["won_revenue_usd"] += _extract_won_revenue_usd(
                ld.get("lead_amount"),
                ld.get("lead_monthly_value"),
            )

    # Compute RP100 values first so relative median can inform boost tiers
    rp100_by_source: dict[str, float] = {}
    positive_rp100_vals: list[float] = []
    for src_name, b in source_buckets.items():
        contacted = int(b["contacted"])
        won_rev = round(float(b["won_revenue_usd"]), 2)
        rp100 = round((won_rev * 100.0) / contacted, 2) if contacted > 0 else 0.0
        rp100_by_source[src_name] = rp100
        if won_rev > 0.0 and rp100 > 0.0:
            positive_rp100_vals.append(rp100)

    positive_rp100_vals.sort()
    if positive_rp100_vals:
        mid = len(positive_rp100_vals) // 2
        if len(positive_rp100_vals) % 2 == 1:
            median_pos_rp100 = positive_rp100_vals[mid]
        else:
            median_pos_rp100 = (positive_rp100_vals[mid - 1] + positive_rp100_vals[mid]) / 2.0
    else:
        median_pos_rp100 = 0.0

    sources_out: list[dict[str, Any]] = []
    weights_out: dict[str, float] = {}
    tot_candidates = 0
    tot_contacted = 0
    tot_read = 0
    tot_pos = 0
    tot_booked = 0
    tot_won = 0
    tot_rev = 0.0
    tot_junk = 0

    for src_name, b in source_buckets.items():
        total_cand = int(b["total_candidates"])
        contacted = int(b["contacted"])
        read_n = int(b["read"])
        pos_n = int(b["positive_replies"])
        booked_n = int(b["calls_booked"])
        won_n = int(b["won_count"])
        won_rev = round(float(b["won_revenue_usd"]), 2)
        junk_n = int(b["junk_count"])
        rp100 = rp100_by_source[src_name]
        junk_denom = max(total_cand, contacted)
        junk_rate = _pct(junk_n, junk_denom)

        weight, rec_label = _recommend_source_weight(
            total_candidates=total_cand,
            contacted=contacted,
            positive_replies=pos_n,
            calls_booked=booked_n,
            won_count=won_n,
            won_revenue_usd=won_rev,
            rp100_usd=rp100,
            junk_rate_pct=junk_rate,
            median_positive_rp100=median_pos_rp100,
            positive_rp100_source_count=len(positive_rp100_vals),
        )
        weights_out[src_name] = weight
        sources_out.append(
            {
                "lead_source": src_name,
                "total_candidates": total_cand,
                "contacted": contacted,
                "read": read_n,
                "read_rate_pct": _pct(read_n, contacted),
                "positive_replies": pos_n,
                "positive_reply_rate_pct": _pct(pos_n, contacted),
                "calls_booked": booked_n,
                "won_count": won_n,
                "won_revenue_usd": won_rev,
                "rp100_usd": rp100,
                "junk_count": junk_n,
                "junk_rate_pct": junk_rate,
                "recommended_quota_weight": weight,
                "recommendation": rec_label,
            }
        )

        tot_candidates += total_cand
        tot_contacted += contacted
        tot_read += read_n
        tot_pos += pos_n
        tot_booked += booked_n
        tot_won += won_n
        tot_rev += won_rev
        tot_junk += junk_n

    sources_out.sort(
        key=lambda x: (
            -x["rp100_usd"],
            -x["calls_booked"],
            -x["positive_replies"],
            -x["contacted"],
            x["lead_source"],
        )
    )
    tot_rev_rounded = round(tot_rev, 2)
    tot_rp100 = round((tot_rev_rounded * 100.0) / tot_contacted, 2) if tot_contacted > 0 else 0.0

    return {
        "days": safe_days,
        "totals": {
            "total_candidates": tot_candidates,
            "contacted": tot_contacted,
            "read": tot_read,
            "read_rate_pct": _pct(tot_read, tot_contacted),
            "positive_replies": tot_pos,
            "positive_reply_rate_pct": _pct(tot_pos, tot_contacted),
            "calls_booked": tot_booked,
            "won_count": tot_won,
            "won_revenue_usd": tot_rev_rounded,
            "rp100_usd": tot_rp100,
            "junk_count": tot_junk,
            "junk_rate_pct": _pct(tot_junk, max(tot_candidates, tot_contacted)),
        },
        "sources": sources_out,
        "weights": weights_out,
    }


def get_source_roi_weights(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
) -> dict[str, float]:
    """Return {lead_source: recommended_quota_weight} map for leadgen quota reallocation."""
    return dict(compute_rp100_and_source_weights(conn, days=days)["weights"])
