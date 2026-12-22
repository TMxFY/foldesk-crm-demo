from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3

from app.db import (
    CLOSED_WAITING_STATUSES,
    STATUSES,
    UNQUALIFIED_STATUS_ALIASES,
    as_dict,
    clean_tg_username,
    clean_tg_username_lookup,
    create_pipeline_stage,
    get_table_columns,
    is_newer_dialog_snapshot_unbacked,
    list_pipeline_stages,
    normalize_status,
    sql_norm_tg_username_expr,
    status_to_airtable,
    update_pipeline_stage,
    utc_now,
    valid_statuses,
)
from app.digest import _norm_ts
from app.events import add_lead_event, list_lead_events, record_lead_event
from app.notes import notes_for_card
from app.properties import list_lead_properties
from app.tasks import list_tasks

PROVIDERS = ("telegram", "whatsapp")


def _add_hours_iso(iso_str: str | None, hours: int | None) -> str | None:
    if not iso_str:
        return None
    s = str(iso_str).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
    except ValueError:
        return None
    target = dt + timedelta(hours=max(0, int(hours or 0)))
    return target.strftime("%Y-%m-%dT%H:%M:%S")


def _dialogs_has_read_outbox_col(conn) -> bool:
    try:
        cols = {
            str(r["name"] if hasattr(r, "keys") else r[1])
            for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()
        }
        return "read_outbox_max_id" in cols
    except Exception:
        return False


def _recipients_has_read_at_col(conn) -> bool:
    try:
        cols = {
            str(r["name"] if hasattr(r, "keys") else r[1])
            for r in conn.execute("PRAGMA table_info(campaign_recipients)").fetchall()
        }
        return "read_at" in cols
    except Exception:
        return False


def _collect_enrich_maps(conn) -> dict:
    rec_by_lid: dict[int, dict] = {}
    rec_by_tg: dict[int, dict] = {}
    rec_by_uname: dict[str, dict] = {}
    rec_by_phone: dict[str, dict] = {}

    step_delay_by_key: dict[tuple[int, int], int | None] = {}
    for sr in conn.execute(
        "SELECT campaign_id, step_order, delay_hours FROM campaign_steps"
    ).fetchall():
        step_delay_by_key[(int(sr[0]), int(sr[1]))] = sr[2]

    read_at_sql = "cr.read_at" if _recipients_has_read_at_col(conn) else "NULL AS read_at"
    rec_rows = conn.execute(
        f"""
        SELECT cr.id, cr.campaign_id, cr.lead_id, cr.telegram_user_id,
               cr.username, cr.phone, cr.status, cr.current_step,
               cr.last_sent_at, {read_at_sql}, cr.sent_account_id, cr.assigned_account_id
        FROM campaign_recipients cr
        ORDER BY cr.updated_at DESC, cr.id DESC
        """
    ).fetchall()
    for r in rec_rows:
        cid = r[1]
        lead_id = r[2]
        tg_uid = r[3]
        uname_raw = r[4]
        phone_raw = r[5]
        cur_step = r[7]
        next_delay = (
            step_delay_by_key.get((int(cid), int(cur_step or 0) + 1))
            if cid is not None
            else None
        )
        rd = {
            "id": r[0],
            "campaign_id": cid,
            "lead_id": lead_id,
            "telegram_user_id": tg_uid,
            "username": uname_raw,
            "phone": phone_raw,
            "status": r[6],
            "current_step": cur_step,
            "last_sent_at": r[8],
            "read_at": r[9],
            "sent_account_id": r[10],
            "assigned_account_id": r[11],
            "next_delay_hours": next_delay,
        }
        if lead_id is not None:
            rec_by_lid.setdefault(int(lead_id), rd)
        if tg_uid is not None:
            rec_by_tg.setdefault(int(tg_uid), rd)
        uname = _clean_username_lookup(uname_raw)
        if uname:
            rec_by_uname.setdefault(uname, rd)
        ph = (phone_raw or "").strip()
        if ph:
            rec_by_phone.setdefault(ph, rd)

    dlg_by_id: dict[int, dict] = {}
    dlg_by_lid: dict[int, dict] = {}
    dlg_by_tg: dict[int, dict] = {}
    dlg_by_uname: dict[str, dict] = {}
    dlg_by_phone: dict[str, dict] = {}

    read_outbox_sql = (
        "COALESCE(d.read_outbox_max_id, 0) AS read_outbox_max_id"
        if _dialogs_has_read_outbox_col(conn)
        else "0 AS read_outbox_max_id"
    )
    dlg_rows = conn.execute(
        f"""
        SELECT d.id, d.account_id, d.lead_id, d.peer_id, d.username, d.phone,
               d.last_message_at, d.last_message_preview, d.last_from_peer,
               {read_outbox_sql}
        FROM dialogs d
        WHERE d.peer_type = 'user'
        ORDER BY d.last_message_at DESC, d.id DESC
        """
    ).fetchall()
    for r in dlg_rows:
        did = int(r[0])
        d_lead_id = r[2]
        d_peer_id = r[3]
        d_uname_raw = r[4]
        d_phone_raw = r[5]
        dd = {
            "id": did,
            "account_id": r[1],
            "lead_id": d_lead_id,
            "peer_id": d_peer_id,
            "username": d_uname_raw,
            "phone": d_phone_raw,
            "last_message_at": r[6],
            "last_message_preview": r[7],
            "last_from_peer": r[8],
            "read_outbox_max_id": r[9],
        }
        dlg_by_id[did] = dd
        if d_lead_id is not None:
            dlg_by_lid.setdefault(int(d_lead_id), dd)
        if d_peer_id is not None:
            dlg_by_tg.setdefault(int(d_peer_id), dd)
        uname = _clean_username_lookup(d_uname_raw)
        if uname:
            dlg_by_uname.setdefault(uname, dd)
        ph = (d_phone_raw or "").strip()
        if ph:
            dlg_by_phone.setdefault(ph, dd)

    acc_by_id: dict[int, dict] = {}
    for r in conn.execute("SELECT id, phone, telegram_name, telegram_username FROM accounts").fetchall():
        aid = int(r[0])
        acc_by_id[aid] = {
            "id": aid,
            "phone": r[1],
            "telegram_name": r[2],
            "telegram_username": r[3],
        }

    return {
        "rec_by_lid": rec_by_lid,
        "rec_by_tg": rec_by_tg,
        "rec_by_uname": rec_by_uname,
        "rec_by_phone": rec_by_phone,
        "dlg_by_id": dlg_by_id,
        "dlg_by_lid": dlg_by_lid,
        "dlg_by_tg": dlg_by_tg,
        "dlg_by_uname": dlg_by_uname,
        "dlg_by_phone": dlg_by_phone,
        "msg_stats_by_dlg": {},
        "acc_by_id": acc_by_id,
    }


def _populate_msg_stats(
    conn, dialog_ids_filter: set[int] | None = None
) -> dict[int, tuple[int, int, int]]:
    msg_stats_by_dlg: dict[int, tuple[int, int, int]] = {}
    base_select = """
        SELECT dialog_id,
               MAX(CASE WHEN direction = 'out' THEN COALESCE(telegram_message_id, 0) ELSE 0 END) AS max_out_tg_id,
               SUM(CASE WHEN direction = 'out' THEN 1 ELSE 0 END) AS out_count,
               SUM(CASE WHEN direction = 'in' THEN 1 ELSE 0 END) AS in_count
        FROM messages
    """
    if dialog_ids_filter is None:
        rows = conn.execute(f"{base_select} GROUP BY dialog_id").fetchall()
        for mr in rows:
            did = mr[0]
            if did is not None:
                msg_stats_by_dlg[int(did)] = (
                    int(mr[1] or 0),
                    int(mr[2] or 0),
                    int(mr[3] or 0),
                )
        return msg_stats_by_dlg

    clean_ids = sorted({int(d) for d in dialog_ids_filter if d is not None})
    for start in range(0, len(clean_ids), 400):
        chunk = clean_ids[start : start + 400]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"{base_select} WHERE dialog_id IN ({ph}) GROUP BY dialog_id",
            chunk,
        ).fetchall()
        for mr in rows:
            did = mr[0]
            if did is not None:
                msg_stats_by_dlg[int(did)] = (
                    int(mr[1] or 0),
                    int(mr[2] or 0),
                    int(mr[3] or 0),
                )
    return msg_stats_by_dlg


def _resolve_cached_dialog(data_row, cache: dict) -> dict | None:
    dlg = None
    dialog_id = data_row["dialog_id"]
    lid = data_row["id"]
    tg_id = data_row["telegram_user_id"]
    username = data_row["username"]
    phone = data_row["phone"]
    if dialog_id is not None:
        dlg = cache["dlg_by_id"].get(int(dialog_id))
    if dlg is None and lid is not None:
        dlg = cache["dlg_by_lid"].get(int(lid))
    if dlg is None and tg_id is not None:
        dlg = cache["dlg_by_tg"].get(int(tg_id))
    if dlg is None and username:
        dlg = cache["dlg_by_uname"].get(_clean_username_lookup(username))
    if dlg is None and phone:
        dlg = cache["dlg_by_phone"].get(str(phone).strip())
    return dlg


def _build_enrich_cache(
    conn, *, dialog_ids_filter: set[int] | None = None
) -> dict:
    maps = _collect_enrich_maps(conn)
    maps["msg_stats_by_dlg"] = _populate_msg_stats(conn, dialog_ids_filter)
    return maps


def _enrich_lead(conn, data: dict | None, cache: dict | None = None) -> dict | None:
    if data is None:
        return None
    data["provider"] = data.get("provider") or "telegram"
    lid = data.get("id")
    acc_id = data.get("account_id")
    tg_id = data.get("telegram_user_id")
    username = data.get("username")
    phone = data.get("phone")
    dialog_id = data.get("dialog_id")

    if cache is not None:
        rec = None
        if lid is not None:
            rec = cache["rec_by_lid"].get(int(lid))
        if rec is None and tg_id is not None:
            rec = cache["rec_by_tg"].get(int(tg_id))
        if rec is None and username:
            rec = cache["rec_by_uname"].get(_clean_username_lookup(username))
        if rec is None and phone:
            rec = cache["rec_by_phone"].get(str(phone).strip())
    else:
        # 1. Campaign recipient info
        rec_clauses = []
        rec_params = []
        if lid is not None:
            rec_clauses.append("cr.lead_id = ?")
            rec_params.append(int(lid))
        if tg_id is not None:
            rec_clauses.append("cr.telegram_user_id = ?")
            rec_params.append(int(tg_id))
        clean_uname_lookup = _clean_username_lookup(username)
        if clean_uname_lookup:
            rec_clauses.append(f"(cr.username IS NOT NULL AND {_sql_norm_uname_expr('cr.username')} = ?)")
            rec_params.append(clean_uname_lookup)
        if phone:
            rec_clauses.append("(cr.phone IS NOT NULL AND cr.phone = ?)")
            rec_params.append(str(phone))

        rec_row = None
        if rec_clauses:
            rec_row = conn.execute(
                f"""
                SELECT cr.*,
                       (
                           SELECT cs.delay_hours
                           FROM campaign_steps cs
                           WHERE cs.campaign_id = cr.campaign_id
                             AND cs.step_order = cr.current_step + 1
                           LIMIT 1
                       ) AS next_delay_hours
                FROM campaign_recipients cr
                WHERE {' OR '.join(rec_clauses)}
                ORDER BY (cr.lead_id = ?) DESC, cr.updated_at DESC, cr.id DESC
                LIMIT 1
                """,
                [*rec_params, int(lid) if lid is not None else -1],
            ).fetchone()
        rec = as_dict(rec_row) if rec_row is not None else None

    if rec is not None:
        data["campaign_status"] = rec.get("status")
        data["campaign_step"] = rec.get("current_step")
        data["last_sent_at"] = rec.get("last_sent_at")
        if (
            rec.get("status") == "in_progress"
            and rec.get("last_sent_at")
            and rec.get("next_delay_hours") is not None
        ):
            delay_h = int(rec["next_delay_hours"] or 0)
            if delay_h > 0:
                data["next_followup_at"] = _add_hours_iso(rec["last_sent_at"], delay_h)
            else:
                data["next_followup_at"] = rec["last_sent_at"]
        else:
            data["next_followup_at"] = None
    else:
        data["campaign_status"] = None
        data["campaign_step"] = None
        data["last_sent_at"] = None
        data["next_followup_at"] = None

    if cache is not None:
        dlg = None
        if dialog_id is not None:
            dlg = cache["dlg_by_id"].get(int(dialog_id))
        if dlg is None and lid is not None:
            dlg = cache["dlg_by_lid"].get(int(lid))
        if dlg is None and tg_id is not None:
            dlg = cache["dlg_by_tg"].get(int(tg_id))
        if dlg is None and username:
            dlg = cache["dlg_by_uname"].get(_clean_username_lookup(username))
        if dlg is None and phone:
            dlg = cache["dlg_by_phone"].get(str(phone).strip())
    else:
        # 2. Dialog info
        dlg_clauses = []
        dlg_params = []
        if dialog_id is not None:
            dlg_clauses.append("d.id = ?")
            dlg_params.append(int(dialog_id))
        if lid is not None:
            dlg_clauses.append("d.lead_id = ?")
            dlg_params.append(int(lid))
        if tg_id is not None:
            dlg_clauses.append("d.peer_id = ?")
            dlg_params.append(int(tg_id))
        clean_dlg_uname = _clean_username_lookup(username)
        if clean_dlg_uname:
            dlg_clauses.append(f"(d.username IS NOT NULL AND {_sql_norm_uname_expr('d.username')} = ?)")
            dlg_params.append(clean_dlg_uname)
        if phone:
            dlg_clauses.append("(d.phone IS NOT NULL AND d.phone = ?)")
            dlg_params.append(str(phone))

        dlg_row = None
        if dlg_clauses:
            read_outbox_sql = (
                "COALESCE(d.read_outbox_max_id, 0) AS read_outbox_max_id"
                if _dialogs_has_read_outbox_col(conn)
                else "0 AS read_outbox_max_id"
            )
            dlg_row = conn.execute(
                f"""
                SELECT d.id, d.account_id, d.last_message_at, d.last_message_preview, d.last_from_peer,
                       {read_outbox_sql}
                FROM dialogs d
                WHERE d.peer_type = 'user' AND ({' OR '.join(dlg_clauses)})
                ORDER BY (d.id = ?) DESC, (d.lead_id = ?) DESC, d.last_message_at DESC, d.id DESC
                LIMIT 1
                """,
                [
                    *dlg_params,
                    int(dialog_id) if dialog_id is not None else -1,
                    int(lid) if lid is not None else -1,
                ],
            ).fetchone()
        dlg = as_dict(dlg_row) if dlg_row is not None else None

    if dlg is not None:
        if data.get("dialog_id") is None and dlg.get("id") is not None:
            data["dialog_id"] = int(dlg["id"])
        data["last_message_at"] = dlg.get("last_message_at")
        data["last_message_preview"] = dlg.get("last_message_preview")
        data["last_from_peer"] = dlg.get("last_from_peer")
    else:
        data["last_message_at"] = None
        data["last_message_preview"] = None
        data["last_from_peer"] = None

    max_out_tg_id = 0
    out_count = 0
    in_count = 0
    matched_dlg_id = (
        int(dlg["id"]) if (dlg is not None and dlg.get("id") is not None) else None
    )
    if matched_dlg_id is not None:
        if cache is not None:
            max_out_tg_id, out_count, in_count = cache.get("msg_stats_by_dlg", {}).get(
                matched_dlg_id, (0, 0, 0)
            )
        else:
            mstat_row = conn.execute(
                """
                SELECT
                    MAX(CASE WHEN direction = 'out' THEN COALESCE(telegram_message_id, 0) ELSE 0 END) AS max_out_tg_id,
                    SUM(CASE WHEN direction = 'out' THEN 1 ELSE 0 END) AS out_count,
                    SUM(CASE WHEN direction = 'in' THEN 1 ELSE 0 END) AS in_count
                FROM messages
                WHERE dialog_id = ?
                """,
                (matched_dlg_id,),
            ).fetchone()
            if mstat_row is not None:
                max_out_tg_id = int(mstat_row["max_out_tg_id"] or 0)
                out_count = int(mstat_row["out_count"] or 0)
                in_count = int(mstat_row["in_count"] or 0)

    read_outbox_max_id = int((dlg or {}).get("read_outbox_max_id") or 0)
    rec_read_at = (
        (str(rec.get("read_at")).strip() or None)
        if (rec and rec.get("read_at"))
        else None
    )
    has_replied = bool(
        (dlg and int(dlg.get("last_from_peer") or 0) == 1)
        or (rec and str(rec.get("status") or "").strip().lower() == "replied")
    )
    has_outgoing = bool(
        (out_count > 0)
        or (
            dlg
            and int(dlg.get("last_from_peer") or 0) == 0
            and (dlg.get("last_message_preview") or dlg.get("last_message_at"))
        )
        or (rec and int(rec.get("current_step") or 0) >= 1)
    )
    if has_replied:
        read_status = "replied"
        last_message_is_read = True
    elif has_outgoing:
        if max_out_tg_id > 0 and read_outbox_max_id > 0:
            is_read = bool(max_out_tg_id <= read_outbox_max_id)
        else:
            is_read = bool(rec_read_at)
        read_status = "read" if is_read else "unread"
        last_message_is_read = is_read
    else:
        read_status = "not_sent"
        last_message_is_read = None

    data["read_status"] = read_status
    data["last_message_is_read"] = last_message_is_read
    data["read_at"] = rec_read_at
    data["read_outbox_max_id"] = read_outbox_max_id

    eff_dialog_id = data.get("dialog_id")
    if eff_dialog_id is not None and not data.get("avatar_url"):
        data["avatar_url"] = f"/api/dialogs/{int(eff_dialog_id)}/avatar"
    elif "avatar_url" not in data:
        data["avatar_url"] = None

    # 3. Account info
    def _fetch_acc_row(target_aid: int | None) -> dict | None:
        if target_aid is None:
            return None
        if cache is not None:
            return cache["acc_by_id"].get(int(target_aid))
        row_a = conn.execute(
            "SELECT phone, telegram_name, telegram_username FROM accounts WHERE id = ?",
            (int(target_aid),),
        ).fetchone()
        return as_dict(row_a) if row_a is not None else None

    sent_acc_id = None
    if rec is not None and rec.get("sent_account_id") is not None:
        sent_acc_id = int(rec["sent_account_id"])
    elif dlg is not None and dlg.get("account_id") is not None and (has_outgoing or has_replied or out_count > 0):
        sent_acc_id = int(dlg["account_id"])

    eff_acc_id = sent_acc_id
    if eff_acc_id is None and dlg is not None and dlg.get("account_id") is not None:
        eff_acc_id = int(dlg["account_id"])
    if eff_acc_id is None and acc_id is not None:
        eff_acc_id = int(acc_id)
    if eff_acc_id is None and rec is not None and rec.get("assigned_account_id") is not None:
        eff_acc_id = int(rec["assigned_account_id"])

    acc = _fetch_acc_row(eff_acc_id)
    sent_acc = acc if (sent_acc_id is not None and sent_acc_id == eff_acc_id) else _fetch_acc_row(sent_acc_id)

    if acc is not None:
        data["account_phone"] = acc.get("phone")
        data["account_username"] = clean_tg_username(acc.get("telegram_username")) or None
        data["account_name"] = (
            acc.get("telegram_name")
            or acc.get("telegram_username")
            or acc.get("phone")
        )
    else:
        data["account_phone"] = None
        data["account_username"] = None
        data["account_name"] = None

    data["sent_account_id"] = int(sent_acc_id) if sent_acc_id is not None else None
    data["sent_account_username"] = (
        (clean_tg_username(sent_acc.get("telegram_username")) or None) if sent_acc is not None else None
    )

    return data


def _parse_offer_type(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw).strip()
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
    return [part.strip() for part in s.split(",") if part.strip()]


def _serialize_offer_type(raw) -> str | None:
    items = _parse_offer_type(raw)
    if not items:
        return None
    return json.dumps(items, ensure_ascii=False)


def _public(row, conn=None, cache: dict | None = None) -> dict | None:
    data = as_dict(row)
    if data is None:
        return None
    data["provider"] = data.get("provider") or "telegram"
    data["amount"] = int(data.get("amount") or 0)
    data["monthly_value"] = int(data.get("monthly_value") or 0)
    data["currency"] = data.get("currency") or "USD"
    data["offer_type"] = _parse_offer_type(data.get("offer_type"))
    st = data.get("status") or "new"
    data["airtable_status"] = data.get("airtable_status") or status_to_airtable(st)
    if conn is not None:
        return _enrich_lead(conn, data, cache=cache)
    return data


def _clean_amount(value) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ValueError("Некорректный бюджет")
    if isinstance(value, (int, float)):
        amt = int(round(value))
        if amt < 0:
            raise ValueError("Бюджет не может быть отрицательным")
        return amt
    raw = str(value).strip().replace(",", "").replace(" ", "").lstrip("$€₽")
    if not raw:
        return 0
    try:
        amt = int(round(float(raw)))
    except (TypeError, ValueError):
        raise ValueError("Некорректный бюджет") from None
    if amt < 0:
        raise ValueError("Бюджет не может быть отрицательным")
    return amt


def _clean_currency(value) -> str:
    if value is None:
        return "USD"
    cleaned = str(value).strip().upper()
    return cleaned or "USD"


def _clean_username(username):
    cleaned = clean_tg_username(username)
    return cleaned or None


def _clean_username_lookup(username) -> str:
    return clean_tg_username_lookup(username)


def _sql_norm_uname_expr(col: str) -> str:
    return sql_norm_tg_username_expr(col)


def _blank(value):
    if value is None:
        return None
    return str(value).strip() or None


def _account_provider(conn, account_id) -> str:
    if account_id is None:
        return "telegram"
    try:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(account_id),)).fetchone()
    except Exception:
        row = None
    if row is None:
        return "telegram"
    data = as_dict(row)
    prov = (data.get("provider") or "telegram").strip().lower()
    return prov if prov in PROVIDERS else "telegram"


def _resolve_provider(conn, provider: str | None, account_id=None) -> str:
    if provider is not None and str(provider).strip():
        prov = str(provider).strip().lower()
        if prov not in PROVIDERS:
            raise ValueError("Неизвестный провайдер")
        return prov
    return _account_provider(conn, account_id)


def _phone_digits_id(phone: str | None) -> int | None:
    if not phone:
        return None
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) >= 7:
        return int(digits[-15:])
    return None


def _normalize_e164_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    raw = str(phone).strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 7:
        return f"+{digits[-15:]}"
    return raw


def _find_dialog_lead(conn, account_id, telegram_user_id=None, phone=None, provider=None):
    if telegram_user_id is not None:
        row = conn.execute(
            """
            SELECT * FROM leads
            WHERE account_id IS ? AND telegram_user_id = ?
            ORDER BY id LIMIT 1
            """,
            (account_id, telegram_user_id),
        ).fetchone()
        if row is not None:
            return _public(row, conn)
    if phone and (provider == "whatsapp" or telegram_user_id is None):
        norm_p = _normalize_e164_phone(phone)
        p_peer = _phone_digits_id(phone)
        row = conn.execute(
            """
            SELECT * FROM leads
            WHERE account_id IS ?
              AND (
                  phone = ?
                  OR (? IS NOT NULL AND phone = ?)
                  OR (? IS NOT NULL AND telegram_user_id = ?)
              )
            ORDER BY id LIMIT 1
            """,
            (account_id, phone, norm_p, norm_p, p_peer, p_peer),
        ).fetchone()
        if row is not None:
            return _public(row, conn)
    return None


def create_lead(
    conn,
    *,
    account_id=None,
    telegram_user_id=None,
    username=None,
    name=None,
    phone=None,
    status="new",
    note=None,
    next_step=None,
    description=None,
    email=None,
    url=None,
    provider: str | None = None,
    amount: int | float | str | None = 0,
    currency: str | None = "USD",
    company: str | None = None,
    niche: str | None = None,
    offer_type=None,
    offer_details: str | None = None,
    monthly_value: int | float | str | None = 0,
    lead_source: str | None = None,
    next_follow_up: str | None = None,
    last_contacted: str | None = None,
    airtable_record_id: str | None = None,
) -> dict:
    norm_status = normalize_status(status, conn)
    if norm_status not in valid_statuses(conn):
        raise ValueError("Неизвестный статус")
    status = norm_status
    airtable_st = status_to_airtable(status)
    resolved_provider = _resolve_provider(conn, provider, account_id)
    username = _clean_username(username)
    name = (name or "").strip() or None
    phone = (phone or "").strip() or None
    note = _blank(note)
    next_step = None if next_step is None else str(next_step)
    description = _blank(description)
    email = _blank(email)
    url = _blank(url)
    company = _blank(company)
    niche = _blank(niche)
    clean_offer_type = _serialize_offer_type(offer_type)
    offer_details = _blank(offer_details)
    clean_monthly = _clean_amount(monthly_value)
    lead_source = _blank(lead_source)
    next_follow_up = _blank(next_follow_up)
    last_contacted = _blank(last_contacted)
    airtable_record_id = _blank(airtable_record_id)
    clean_amt = _clean_amount(amount)
    clean_cur = _clean_currency(currency)
    if not any((name, username, phone, telegram_user_id)):
        raise ValueError("Укажите имя, username, телефон или telegram id")

    if resolved_provider == "whatsapp":
        if phone:
            phone = _normalize_e164_phone(phone)
        if telegram_user_id is None and phone:
            telegram_user_id = _phone_digits_id(phone)
        if phone:
            p_peer = _phone_digits_id(phone)
            dup = conn.execute(
                """
                SELECT id FROM leads
                WHERE account_id IS ?
                  AND (phone = ? OR (? IS NOT NULL AND telegram_user_id = ?))
                  AND COALESCE(provider, 'telegram') = 'whatsapp'
                LIMIT 1
                """,
                (account_id, phone, p_peer, p_peer),
            ).fetchone()
            if dup is not None:
                raise ValueError("Лид с таким телефоном уже есть")

    now = utc_now()
    try:
        cur = conn.execute(
            """
            INSERT INTO leads (
                account_id, telegram_user_id, username, name, phone,
                status, note, next_step, created_at, updated_at,
                description, email, url, provider, amount, currency,
                company, niche, offer_type, offer_details, monthly_value,
                lead_source, next_follow_up, last_contacted, airtable_record_id, airtable_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                telegram_user_id,
                username,
                name,
                phone,
                status,
                note,
                next_step,
                now,
                now,
                description,
                email,
                url,
                resolved_provider,
                clean_amt,
                clean_cur,
                company,
                niche,
                clean_offer_type,
                offer_details,
                clean_monthly,
                lead_source,
                next_follow_up,
                last_contacted,
                airtable_record_id,
                airtable_st,
            ),
        )
        new_id = int(cur.lastrowid)
        label = name or (f"@{username}" if username else (phone or str(telegram_user_id or new_id)))
        record_lead_event(
            conn,
            new_id,
            "created",
            f"Создан лид {label}",
            {
                "status": status,
                "provider": resolved_provider,
                "amount": clean_amt,
                "currency": clean_cur,
            },
            created_at=now,
        )
        if clean_amt > 0:
            record_lead_event(
                conn,
                new_id,
                "amount_changed",
                f"Установлен бюджет: {clean_amt} {clean_cur}",
                {"old_amount": 0, "new_amount": clean_amt, "currency": clean_cur},
                created_at=now,
            )
        if note:
            record_lead_event(
                conn,
                new_id,
                "note_added",
                "Добавлена заметка при создании лида",
                {"body": str(note)[:200], "source": "lead_create"},
                created_at=now,
            )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        message = str(exc).upper()
        if "UNIQUE" in message:
            raise ValueError("Лид с таким telegram id уже есть") from exc
        raise ValueError("Некорректные данные лида") from exc
    row = conn.execute("SELECT * FROM leads WHERE id = ?", (cur.lastrowid,)).fetchone()
    out = _public(row, conn)
    out["events"] = list_lead_events(conn, int(cur.lastrowid))
    return out


def get_lead(conn, lead_id: int) -> dict:
    row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if row is None:
        raise LookupError("lead")
    lead = _public(row, conn)
    lead["events"] = list_lead_events(conn, lead_id)
    return lead


def _folder_title(conn, folder_id):
    if not folder_id:
        return None
    found = conn.execute(
        "SELECT title FROM folders WHERE id = ?",
        (folder_id,),
    ).fetchone()
    if found is None:
        return None
    return found["title"]


def _own_folder(conn, lead_row, folder_id):
    if folder_id is None or folder_id == "":
        return None
    try:
        folder_id = int(folder_id)
    except (TypeError, ValueError):
        raise ValueError("Некорректная папка") from None
    folder = conn.execute(
        "SELECT id, account_id FROM folders WHERE id = ?",
        (folder_id,),
    ).fetchone()
    if folder is None:
        raise ValueError("Папка не найдена")
    account_id = lead_row["account_id"]
    if account_id is None:
        raise ValueError("У лида нет аккаунта")
    if int(folder["account_id"]) != int(account_id):
        raise ValueError("Папка другого аккаунта")
    return int(folder["id"])


def lead_card(conn, lead_id: int) -> dict:
    lead = get_lead(conn, lead_id)
    card = dict(lead)
    card["folder_name"] = _folder_title(conn, lead.get("folder_id"))
    card["notes"] = notes_for_card(conn, lead)
    card["tasks"] = list_tasks(conn, lead_id)
    card["properties"] = list_lead_properties(conn, lead_id)
    card["events"] = list_lead_events(conn, lead_id)
    return card


def update_lead(conn, lead_id: int, **fields) -> dict:
    allowed = {
        "status", "note", "next_step", "name", "description", "email", "url", "folder_id",
        "phone", "provider", "amount", "currency", "company", "niche", "offer_type",
        "offer_details", "monthly_value", "lead_source", "next_follow_up", "last_contacted",
        "airtable_record_id", "airtable_status", "airtable_synced_at", "username",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError("Нельзя менять: " + ", ".join(sorted(unknown)))
    row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if row is None:
        raise LookupError("lead")
    if not fields:
        out = _public(row, conn)
        out["events"] = list_lead_events(conn, lead_id)
        return out
    if "status" in fields:
        norm_st = normalize_status(fields["status"], conn)
        if norm_st not in valid_statuses(conn):
            raise ValueError("Неизвестный статус")
        fields["status"] = norm_st
        if "airtable_status" not in fields:
            fields["airtable_status"] = status_to_airtable(norm_st)
    if "provider" in fields and fields["provider"] is not None:
        fields["provider"] = _resolve_provider(conn, fields["provider"], row["account_id"])
    if "folder_id" in fields:
        fields["folder_id"] = _own_folder(conn, row, fields["folder_id"])
    if "amount" in fields:
        fields["amount"] = _clean_amount(fields["amount"])
    if "monthly_value" in fields:
        fields["monthly_value"] = _clean_amount(fields["monthly_value"])
    if "currency" in fields:
        fields["currency"] = _clean_currency(fields["currency"])
    if "offer_type" in fields:
        fields["offer_type"] = _serialize_offer_type(fields["offer_type"])
    if "username" in fields:
        fields["username"] = _clean_username(fields["username"])
    if "name" in fields and fields["name"] is not None:
        fields["name"] = str(fields["name"]).strip() or None
    for key in (
        "description", "email", "url", "phone", "company", "niche",
        "offer_details", "lead_source", "next_follow_up", "last_contacted",
        "airtable_record_id", "airtable_status", "airtable_synced_at",
    ):
        if key in fields and fields[key] is not None:
            fields[key] = str(fields[key]).strip() or None

    now = utc_now()
    old_status = row["status"]
    old_amount = int(row["amount"] or 0) if "amount" in row.keys() else 0
    old_currency = (row["currency"] if "currency" in row.keys() else None) or "USD"
    old_note = (row["note"] or "").strip()

    assignments = ", ".join(f"{key} = ?" for key in fields)
    values = list(fields.values())
    values.append(now)
    values.append(lead_id)
    conn.execute(
        f"UPDATE leads SET {assignments}, updated_at = ? WHERE id = ?",
        values,
    )

    if "status" in fields and fields["status"] != old_status:
        record_lead_event(
            conn,
            lead_id,
            "status_changed",
            f"Стадия изменена: {old_status} → {fields['status']}",
            {"old_status": old_status, "new_status": fields["status"]},
            created_at=now,
        )
        if fields["status"] == "unqualified":
            try:
                lead_cols = get_table_columns(conn, "leads")
                if "snooze_until" in lead_cols:
                    conn.execute(
                        "UPDATE leads SET snooze_until = NULL WHERE id = ?",
                        (lead_id,),
                    )
            except sqlite3.OperationalError:
                pass
            try:
                from app.outreach import global_stop_all_channels_for_lead

                global_stop_all_channels_for_lead(
                    conn,
                    lead_id,
                    reason="unqualified",
                    source_channel="crm",
                    clear_snooze=True,
                    include_company_siblings=False,
                )
            except (ImportError, sqlite3.OperationalError):
                pass
    if "amount" in fields and int(fields["amount"] or 0) != old_amount:
        new_cur = fields.get("currency") or old_currency
        record_lead_event(
            conn,
            lead_id,
            "amount_changed",
            f"Бюджет изменён: {old_amount} → {int(fields['amount'] or 0)} {new_cur}",
            {
                "old_amount": old_amount,
                "new_amount": int(fields["amount"] or 0),
                "currency": new_cur,
            },
            created_at=now,
        )
    if "note" in fields:
        new_note = (fields["note"] or "").strip()
        if new_note and new_note != old_note:
            record_lead_event(
                conn,
                lead_id,
                "note_added",
                "Обновлена заметка в карточке",
                {"body": new_note[:200], "source": "lead_field"},
                created_at=now,
            )

    conn.commit()
    updated = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    out = _public(updated, conn)
    out["events"] = list_lead_events(conn, lead_id)
    return out


def _normalize_lead_filters(
    conn,
    status: str | None = None,
    folder_id: int | None = None,
    provider: str | None = None,
) -> tuple[str | None, int | None, str | None, str, list]:
    if status is not None and str(status).strip() != "":
        norm_st = normalize_status(status, conn)
        if norm_st not in valid_statuses(conn):
            raise ValueError("Неизвестный статус")
        status = norm_st
    clean_provider = None
    if provider is not None and str(provider).strip() != "":
        clean_provider = str(provider).strip().lower()
        if clean_provider not in PROVIDERS:
            raise ValueError("Неизвестный провайдер")
    if folder_id is not None and folder_id != "":
        try:
            folder_id = int(folder_id)
        except (TypeError, ValueError):
            raise ValueError("Некорректная папка") from None
    else:
        folder_id = None
    clauses = []
    params = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if folder_id is not None:
        clauses.append("folder_id = ?")
        params.append(folder_id)
    if clean_provider is not None:
        clauses.append("COALESCE(provider, 'telegram') = ?")
        params.append(clean_provider)
    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return status, folder_id, clean_provider, where_sql, params


def search_leads(
    conn,
    q: str = "",
    status: str | None = None,
    folder_id: int | None = None,
    provider: str | None = None,
) -> list:
    _, _, _, where_sql, params = _normalize_lead_filters(
        conn, status=status, folder_id=folder_id, provider=provider
    )
    sql = f"SELECT * FROM leads{where_sql} ORDER BY updated_at DESC, id DESC"
    raw_rows = conn.execute(sql, params).fetchall()
    enrich_cache = _build_enrich_cache(conn) if raw_rows else None
    rows = [_public(row, conn, cache=enrich_cache) for row in raw_rows]
    needle = (q or "").strip()
    if needle.startswith("@"):
        needle = needle[1:]
    if not needle:
        return rows
    folded = needle.casefold()
    needle_digits = re.sub(r"\D", "", needle)

    def matches(lead: dict) -> bool:
        phone_raw = lead.get("phone") or ""
        phone_digits = re.sub(r"\D", "", phone_raw)
        acc_u = clean_tg_username(lead.get("sent_account_username") or lead.get("account_username"))
        blob = " ".join(
            (
                lead.get("name") or "",
                lead.get("username") or "",
                phone_raw,
                phone_digits,
                str(lead.get("telegram_user_id") or ""),
                lead.get("email") or "",
                lead.get("url") or "",
                lead.get("provider") or "",
                lead.get("company") or "",
                lead.get("niche") or "",
                lead.get("note") or "",
                lead.get("account_name") or "",
                acc_u,
                f"@{acc_u}" if acc_u else "",
            )
        )
        if folded in blob.casefold():
            return True
        if needle_digits and len(needle_digits) >= 3 and needle_digits in phone_digits:
            return True
        return False

    return [lead for lead in rows if matches(lead)]


def search_leads_windowed(
    conn,
    *,
    status: str | None = None,
    folder_id: int | None = None,
    provider: str | None = None,
    per_stage: int = 40,
) -> dict:
    eff_per_stage = max(1, min(int(per_stage or 40), 500))
    _, _, _, where_sql, params = _normalize_lead_filters(
        conn, status=status, folder_id=folder_id, provider=provider
    )
    lead_cols = get_table_columns(conn, "leads")
    st_expr = "LOWER(COALESCE(NULLIF(TRIM(status), ''), 'new'))"
    closed_sql_vals = ", ".join(f"'{s}'" for s in sorted(CLOSED_WAITING_STATUSES))
    active_chip_parts = [f"{st_expr} NOT IN ({closed_sql_vals})"]
    if "airtable_status" in lead_cols:
        active_chip_parts.append(
            f"LOWER(TRIM(COALESCE(airtable_status, ''))) NOT IN ({closed_sql_vals})"
        )
    active_chip_guard = " AND ".join(active_chip_parts)
    amt_expr = (
        "CASE WHEN COALESCE(amount, 0) > 0 THEN ROUND(amount) ELSE 0 END"
        if "amount" in lead_cols
        else "0"
    )
    waiting_videos_sql = (
        f"COALESCE(SUM(CASE WHEN ({active_chip_guard}) AND video_status = 'waiting_videos' THEN 1 ELSE 0 END), 0)"
        if "video_status" in lead_cols
        else "0"
    )
    silent_24h_sql = (
        f"COALESCE(SUM(CASE WHEN ({active_chip_guard}) AND video_status = 'videos_silent_24h' THEN 1 ELSE 0 END), 0)"
        if "video_status" in lead_cols
        else "0"
    )
    call_at_part = (
        " OR TRIM(COALESCE(call_at, '')) != ''"
        if "call_at" in lead_cols
        else ""
    )
    airtable_call_part = (
        " OR LOWER(COALESCE(airtable_status, '')) LIKE '%call%'"
        if "airtable_status" in lead_cols
        else ""
    )
    calls_sql = (
        f"COALESCE(SUM(CASE WHEN ({active_chip_guard}) AND ({st_expr} = 'call_scheduled'{call_at_part}{airtable_call_part}) THEN 1 ELSE 0 END), 0)"
    )
    whale_seg_part = (
        "LOWER(TRIM(COALESCE(segment, ''))) = 'whale'"
        if "segment" in lead_cols
        else "0"
    )
    whale_amt_part = "COALESCE(amount, 0) >= 5000" if "amount" in lead_cols else "0"
    whales_sql = (
        f"COALESCE(SUM(CASE WHEN ({active_chip_guard}) AND ({whale_seg_part} OR {whale_amt_part}) THEN 1 ELSE 0 END), 0)"
    )

    agg_rows = conn.execute(
        f"""
        SELECT
            {st_expr} AS st,
            COUNT(*) AS cnt,
            COALESCE(SUM({amt_expr}), 0) AS amt_sum,
            {waiting_videos_sql} AS wv_cnt,
            {silent_24h_sql} AS s24_cnt,
            {calls_sql} AS call_cnt,
            {whales_sql} AS whales_cnt
        FROM leads{where_sql}
        GROUP BY {st_expr}
        """,
        params,
    ).fetchall()

    stage_counts: dict[str, int] = {}
    stage_sums: dict[str, int] = {}
    waiting_videos_total = 0
    videos_silent_24h_total = 0
    calls_total = 0
    whales_total = 0
    for ar in agg_rows:
        raw_st = str(ar[0] or "new").strip().lower() or "new"
        st_key = "unqualified" if raw_st in UNQUALIFIED_STATUS_ALIASES else raw_st
        cnt_val = int(ar[1] or 0)
        sum_val = int(round(float(ar[2] or 0)))
        stage_counts[st_key] = stage_counts.get(st_key, 0) + cnt_val
        stage_sums[st_key] = stage_sums.get(st_key, 0) + sum_val
        waiting_videos_total += int(ar[3] or 0)
        videos_silent_24h_total += int(ar[4] or 0)
        calls_total += int(ar[5] or 0)
        whales_total += int(ar[6] or 0)

    total_leads = sum(stage_counts.values())
    won_value = stage_sums.get("won", 0)
    lost_value = stage_sums.get("lost", 0)
    unqualified_value = stage_sums.get("unqualified", 0)
    won_leads_count = stage_counts.get("won", 0)
    lost_leads_count = stage_counts.get("lost", 0)
    unqualified_leads_count = stage_counts.get("unqualified", 0)
    active_leads_count = (
        total_leads - won_leads_count - lost_leads_count - unqualified_leads_count
    )
    pipeline_value = sum(
        v for k, v in stage_sums.items() if k not in ("won", "lost", "unqualified")
    )

    win_id_rows = conn.execute(
        f"""
        SELECT id FROM (
            SELECT id,
                   ROW_NUMBER() OVER (
                       PARTITION BY {st_expr}
                       ORDER BY updated_at DESC, id DESC
                   ) AS _rn
            FROM leads{where_sql}
        )
        WHERE _rn <= ?
        """,
        [*params, eff_per_stage],
    ).fetchall()
    win_ids = [int(r[0]) for r in win_id_rows]

    raw_rows: list = []
    for start in range(0, len(win_ids), 450):
        chunk = win_ids[start : start + 450]
        ph = ",".join("?" for _ in chunk)
        raw_rows.extend(
            conn.execute(
                f"SELECT * FROM leads WHERE id IN ({ph})",
                chunk,
            ).fetchall()
        )
    if len(raw_rows) > 1:
        raw_rows.sort(
            key=lambda r: (str(r["updated_at"] or ""), int(r["id"])),
            reverse=True,
        )

    rows: list = []
    if raw_rows:
        maps = _collect_enrich_maps(conn)
        matched_dids: set[int] = set()
        for r in raw_rows:
            dlg = _resolve_cached_dialog(r, maps)
            if dlg is not None and dlg.get("id") is not None:
                matched_dids.add(int(dlg["id"]))
        maps["msg_stats_by_dlg"] = _populate_msg_stats(conn, matched_dids)
        rows = [_public(row, conn, cache=maps) for row in raw_rows]

    return {
        "items": rows,
        "total": total_leads,
        "truncated": total_leads > len(rows),
        "per_stage": eff_per_stage,
        "stage_counts": stage_counts,
        "stage_sums": stage_sums,
        "totals": {
            "total_leads": total_leads,
            "pipeline_value": pipeline_value,
            "won_value": won_value,
            "lost_value": lost_value,
            "unqualified_value": unqualified_value,
            "total_pool_money": pipeline_value + won_value,
            "active_leads_count": active_leads_count,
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


def add_lead_from_dialog(
    conn,
    account_id,
    telegram_user_id,
    username=None,
    name=None,
    phone=None,
    provider=None,
    amount=None,
    currency=None,
    status: str = "new",
    note: str | None = None,
    next_step: str | None = None,
    description: str | None = None,
    email: str | None = None,
    url: str | None = None,
    company: str | None = None,
    niche: str | None = None,
    offer_type: str | list[str] | None = None,
    offer_details: str | None = None,
    monthly_value: int | float | str | None = None,
    lead_source: str | None = None,
    next_follow_up: str | None = None,
    last_contacted: str | None = None,
    airtable_record_id: str | None = None,
) -> dict:
    if telegram_user_id is None and phone:
        telegram_user_id = _phone_digits_id(phone)
    if account_id is None or telegram_user_id is None:
        raise ValueError("Нужны account_id и telegram_user_id")

    dlg = None
    dlg_row = conn.execute(
        """
        SELECT * FROM dialogs
        WHERE account_id = ? AND peer_type = 'user' AND peer_id = ?
        ORDER BY id LIMIT 1
        """,
        (account_id, int(telegram_user_id)),
    ).fetchone()
    if dlg_row is not None:
        dlg = as_dict(dlg_row)
        if not provider and dlg.get("provider"):
            provider = dlg.get("provider")
        if not phone and dlg.get("phone"):
            phone = dlg.get("phone")
        if not username and dlg.get("username"):
            username = dlg.get("username")
        if not name and dlg.get("title"):
            name = dlg.get("title")

    resolved_provider = _resolve_provider(conn, provider, account_id)
    phone = (phone or "").strip() or None
    if resolved_provider == "whatsapp":
        if phone:
            phone = _normalize_e164_phone(phone)
        else:
            peer_str = str(telegram_user_id).strip()
            if peer_str.isdigit() and 7 <= len(peer_str) <= 15 and not peer_str.startswith("900"):
                phone = f"+{peer_str}"

    existing = _find_dialog_lead(
        conn, account_id, telegram_user_id, phone=phone, provider=resolved_provider
    )
    if existing:
        updates = {}
        if phone and not existing.get("phone"):
            updates["phone"] = phone
        if resolved_provider and existing.get("provider") != resolved_provider:
            updates["provider"] = resolved_provider
        if amount is not None and int(_clean_amount(amount)) > 0:
            updates["amount"] = _clean_amount(amount)
        if currency is not None:
            updates["currency"] = _clean_currency(currency)
        if status is not None and str(status).strip() and normalize_status(status, conn) != "new":
            updates["status"] = status
        if monthly_value is not None and int(_clean_amount(monthly_value)) > 0:
            updates["monthly_value"] = _clean_amount(monthly_value)
        for opt_key, opt_val in (
            ("note", note),
            ("next_step", next_step),
            ("description", description),
            ("email", email),
            ("url", url),
            ("company", company),
            ("niche", niche),
            ("offer_type", offer_type),
            ("offer_details", offer_details),
            ("lead_source", lead_source),
            ("next_follow_up", next_follow_up),
            ("last_contacted", last_contacted),
            ("airtable_record_id", airtable_record_id),
        ):
            if opt_val is not None:
                updates[opt_key] = opt_val
        if updates:
            existing = update_lead(conn, existing["id"], **updates)
        lead = existing
    else:
        try:
            lead = create_lead(
                conn,
                account_id=account_id,
                telegram_user_id=telegram_user_id,
                username=username,
                name=name,
                phone=phone,
                provider=resolved_provider,
                status=status if status is not None else "new",
                note=note,
                next_step=next_step,
                description=description,
                email=email,
                url=url,
                amount=amount if amount is not None else 0,
                currency=currency if currency is not None else "USD",
                company=company,
                niche=niche,
                offer_type=offer_type,
                offer_details=offer_details,
                monthly_value=monthly_value if monthly_value is not None else 0,
                lead_source=lead_source,
                next_follow_up=next_follow_up,
                last_contacted=last_contacted,
                airtable_record_id=airtable_record_id,
            )
        except ValueError:
            existing = _find_dialog_lead(
                conn, account_id, telegram_user_id, phone=phone, provider=resolved_provider
            )
            if not existing:
                raise
            lead = existing

    if dlg is not None:
        dlg_id = int(dlg["id"])
        lid = int(lead["id"])
        now = utc_now()
        if dlg.get("lead_id") != lid:
            conn.execute(
                "UPDATE dialogs SET lead_id = ?, updated_at = ? WHERE id = ?",
                (lid, now, dlg_id),
            )
        if lead.get("dialog_id") != dlg_id:
            conn.execute(
                "UPDATE leads SET dialog_id = ?, updated_at = ? WHERE id = ?",
                (dlg_id, now, lid),
            )
        conn.commit()
        lead = get_lead(conn, lid)

    return lead


BULK_ACTIONS = ("set_status", "set_folder", "set_amount", "enroll_campaign", "delete")


def _ensure_lead_amount_columns(conn) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(leads)").fetchall()}
    if "amount" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN amount INTEGER NOT NULL DEFAULT 0")
    if "currency" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD'")


def _valid_statuses(conn) -> set[str]:
    return valid_statuses(conn)


def _has_table(conn, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _record_lead_event_safe(
    conn, lead_id: int, event_type: str, title: str, meta: dict | None = None
) -> None:
    if not _has_table(conn, "lead_events"):
        return
    import json

    try:
        conn.execute(
            """
            INSERT INTO lead_events (lead_id, event_type, title, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                int(lead_id),
                event_type,
                title,
                json.dumps(meta or {}, ensure_ascii=False),
                utc_now(),
            ),
        )
    except Exception:
        pass


def _iter_chunks(items: list[int], size: int = 900):
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _is_synthetic_tg_id(lead_id: int, tg_id) -> bool:
    if tg_id is None:
        return False
    try:
        return int(tg_id) == 900000 + int(lead_id)
    except (TypeError, ValueError):
        return False


def bulk_leads_action(
    conn,
    lead_ids: list[int],
    action: str,
    *,
    status: str | None = None,
    folder_id: int | str | None = None,
    amount: int | float | str | None = None,
    currency: str | None = None,
    campaign_id: int | None = None,
    value=None,
) -> dict:
    _ensure_lead_amount_columns(conn)
    clean_ids: list[int] = []
    seen: set[int] = set()
    for item in lead_ids or []:
        if item is None or isinstance(item, bool):
            continue
        try:
            lid = int(item)
        except (TypeError, ValueError):
            continue
        if lid > 0 and lid not in seen:
            seen.add(lid)
            clean_ids.append(lid)

    if not clean_ids:
        raise ValueError("Выберите хотя бы одного лида")

    act = (action or "").strip().lower()
    if act not in BULK_ACTIONS:
        raise ValueError("Неизвестное массовое действие")

    rows = []
    for chunk in _iter_chunks(clean_ids):
        ph = ",".join("?" for _ in chunk)
        rows.extend(conn.execute(f"SELECT * FROM leads WHERE id IN ({ph})", chunk).fetchall())
    existing_by_id = {int(r["id"]): as_dict(r) for r in rows}
    existing_ids = [lid for lid in clean_ids if lid in existing_by_id]
    if not existing_ids:
        raise LookupError("lead")

    now = utc_now()

    if act == "set_status":
        target_status = status if status is not None else value
        target_status = normalize_status(str(target_status or "").strip(), conn)
        if not target_status or target_status not in _valid_statuses(conn):
            raise ValueError("Неизвестный статус")
        airtable_st = status_to_airtable(target_status)
        lead_cols = get_table_columns(conn, "leads")
        clear_snooze_sql = ", snooze_until = NULL" if (target_status == "unqualified" and "snooze_until" in lead_cols) else ""
        for chunk in _iter_chunks(existing_ids):
            ep = ",".join("?" for _ in chunk)
            conn.execute(
                f"UPDATE leads SET status = ?, airtable_status = ?, updated_at = ?{clear_snooze_sql} WHERE id IN ({ep})",
                [target_status, airtable_st, now, *chunk],
            )
        for lid in existing_ids:
            old_status = existing_by_id[lid].get("status") or "new"
            record_lead_event(
                conn,
                lid,
                "status_changed",
                f"Стадия изменена (массово): {old_status} → {target_status}",
                {
                    "old_status": old_status,
                    "new_status": target_status,
                    "status": target_status,
                    "bulk": True,
                },
                created_at=now,
            )
            if target_status == "unqualified" and str(old_status).strip().lower() != "unqualified":
                try:
                    from app.outreach import global_stop_all_channels_for_lead

                    global_stop_all_channels_for_lead(
                        conn,
                        lid,
                        reason="unqualified",
                        source_channel="crm",
                        clear_snooze=True,
                        include_company_siblings=False,
                    )
                except (ImportError, sqlite3.OperationalError):
                    pass
        conn.commit()
        return {
            "ok": True,
            "action": "set_status",
            "updated": len(existing_ids),
            "lead_ids": existing_ids,
            "status": target_status,
        }

    if act == "set_folder":
        raw_folder = folder_id if folder_id is not None else value
        if raw_folder is None or str(raw_folder).strip().lower() in ("", "0", "none", "null"):
            resolved_folder = None
            for chunk in _iter_chunks(existing_ids):
                ep = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE leads SET folder_id = ?, updated_at = ? WHERE id IN ({ep})",
                    [None, now, *chunk],
                )
            updated_ids = list(existing_ids)
        else:
            try:
                resolved_folder = int(raw_folder)
            except (TypeError, ValueError) as exc:
                raise ValueError("Некорректная папка") from exc
            f_row = conn.execute(
                "SELECT id, account_id FROM folders WHERE id = ?",
                (resolved_folder,),
            ).fetchone()
            if f_row is None:
                raise ValueError("Папка не найдена")
            folder_acc_id = int(f_row["account_id"])
            updated_ids = []
            for lid in existing_ids:
                lead_acc = existing_by_id[lid].get("account_id")
                if lead_acc is None:
                    try:
                        conn.execute(
                            "UPDATE leads SET account_id = ?, folder_id = ?, updated_at = ? WHERE id = ?",
                            (folder_acc_id, resolved_folder, now, lid),
                        )
                        updated_ids.append(lid)
                    except sqlite3.IntegrityError:
                        pass
                elif int(lead_acc) == folder_acc_id:
                    conn.execute(
                        "UPDATE leads SET folder_id = ?, updated_at = ? WHERE id = ?",
                        (resolved_folder, now, lid),
                    )
                    updated_ids.append(lid)
        conn.commit()
        return {
            "ok": True,
            "action": "set_folder",
            "updated": len(updated_ids),
            "lead_ids": updated_ids,
            "folder_id": resolved_folder,
        }

    if act == "set_amount":
        raw_amount = amount if amount is not None else value
        if raw_amount is None or isinstance(raw_amount, bool) or str(raw_amount).strip() == "":
            raise ValueError("Укажите сумму")
        parsed_amount = _clean_amount(raw_amount)
        clean_currency = str(currency).strip().upper() if currency else None
        for chunk in _iter_chunks(existing_ids):
            ep = ",".join("?" for _ in chunk)
            if clean_currency:
                conn.execute(
                    f"UPDATE leads SET amount = ?, currency = ?, updated_at = ? WHERE id IN ({ep})",
                    [parsed_amount, clean_currency, now, *chunk],
                )
            else:
                conn.execute(
                    f"UPDATE leads SET amount = ?, updated_at = ? WHERE id IN ({ep})",
                    [parsed_amount, now, *chunk],
                )
        for lid in existing_ids:
            old_amount = int(existing_by_id[lid].get("amount") or 0)
            resolved_cur = clean_currency or existing_by_id[lid].get("currency") or "USD"
            record_lead_event(
                conn,
                lid,
                "amount_changed",
                f"Бюджет обновлён (массово): {old_amount} → {parsed_amount} {resolved_cur}",
                {
                    "old_amount": old_amount,
                    "new_amount": parsed_amount,
                    "amount": parsed_amount,
                    "currency": resolved_cur,
                    "bulk": True,
                },
                created_at=now,
            )
        conn.commit()
        return {
            "ok": True,
            "action": "set_amount",
            "updated": len(existing_ids),
            "lead_ids": existing_ids,
            "amount": parsed_amount,
            "currency": clean_currency or "USD",
        }

    if act == "enroll_campaign":
        raw_cid = campaign_id if campaign_id is not None else value
        if raw_cid is None or str(raw_cid).strip() == "":
            raise ValueError("Выберите кампанию")
        try:
            cid = int(raw_cid)
        except (TypeError, ValueError) as exc:
            raise ValueError("Некорректная кампания") from exc
        from app.outreach import enroll_leads_from_crm

        res = enroll_leads_from_crm(conn, cid, lead_ids=existing_ids)
        return {
            "ok": True,
            "action": "enroll_campaign",
            "updated": res.get("imported", 0),
            "imported": res.get("imported", 0),
            "skipped": res.get("skipped", 0),
            "campaign_id": cid,
            "lead_ids": existing_ids,
        }

    if act == "delete":
        for chunk in _iter_chunks(existing_ids):
            ep = ",".join("?" for _ in chunk)
            conn.execute(f"DELETE FROM reminders WHERE lead_id IN ({ep})", chunk)
            conn.execute(f"DELETE FROM notes WHERE lead_id IN ({ep})", chunk)
            conn.execute(f"DELETE FROM tasks WHERE lead_id IN ({ep})", chunk)
            conn.execute(f"DELETE FROM property_values WHERE lead_id IN ({ep})", chunk)
            conn.execute(
                f"UPDATE dialogs SET lead_id = NULL, updated_at = ? WHERE lead_id IN ({ep})",
                [now, *chunk],
            )
            conn.execute(
                f"UPDATE campaign_recipients SET lead_id = NULL, updated_at = ? WHERE lead_id IN ({ep})",
                [now, *chunk],
            )
            conn.execute(
                f"UPDATE bot_seen_updates SET lead_id = NULL WHERE lead_id IN ({ep})",
                chunk,
            )
            if _has_table(conn, "lead_events"):
                conn.execute(f"DELETE FROM lead_events WHERE lead_id IN ({ep})", chunk)
            conn.execute(f"DELETE FROM leads WHERE id IN ({ep})", chunk)
        conn.commit()
        return {
            "ok": True,
            "action": "delete",
            "deleted": len(existing_ids),
            "updated": len(existing_ids),
            "lead_ids": existing_ids,
        }

    raise ValueError("Неизвестное массовое действие")


def _norm_dup_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    raw = str(phone).strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if len(digits) >= 7:
        return digits[-15:]
    return raw


def find_duplicate_leads(conn) -> list[dict]:
    _ensure_lead_amount_columns(conn)
    rows = [
        _public(row, conn)
        for row in conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()
    ]
    by_id: dict[int, dict] = {int(r["id"]): r for r in rows if r}
    key_to_ids: dict[tuple[str, str], list[int]] = {}
    key_display: dict[tuple[str, str], str] = {}

    for lead in rows:
        if not lead:
            continue
        lid = int(lead["id"])
        uname = _clean_username(lead.get("username"))
        if uname:
            k = ("username", uname.casefold())
            key_to_ids.setdefault(k, []).append(lid)
            key_display.setdefault(k, f"@{uname}")
        norm_p = _norm_dup_phone(lead.get("phone"))
        if norm_p:
            k = ("phone", norm_p)
            key_to_ids.setdefault(k, []).append(lid)
            key_display.setdefault(k, str(lead.get("phone")).strip())
        tg_id = lead.get("telegram_user_id")
        if tg_id is not None and not _is_synthetic_tg_id(lid, tg_id):
            k = ("telegram_user_id", str(int(tg_id)))
            key_to_ids.setdefault(k, []).append(lid)
            key_display.setdefault(k, str(int(tg_id)))

    parent: dict[int, int] = {lid: lid for lid in by_id}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    dup_keys_per_pair: list[tuple[tuple[str, str], list[int]]] = []
    for k, ids in key_to_ids.items():
        unique_ids = sorted(set(ids))
        if len(unique_ids) >= 2:
            dup_keys_per_pair.append((k, unique_ids))
            first = unique_ids[0]
            for other in unique_ids[1:]:
                union(first, other)

    groups_map: dict[int, list[int]] = {}
    for lid in sorted(by_id):
        root = find(lid)
        groups_map.setdefault(root, []).append(lid)

    result: list[dict] = []
    for root, member_ids in sorted(groups_map.items()):
        if len(member_ids) < 2:
            continue
        member_set = set(member_ids)
        matched_fields: list[str] = []
        match_values: dict[str, str] = {}
        for (field, _norm_val), ids in dup_keys_per_pair:
            if len(member_set.intersection(ids)) >= 2:
                if field not in matched_fields:
                    matched_fields.append(field)
                match_values.setdefault(field, key_display[(field, _norm_val)])

        if not matched_fields:
            continue
        primary_field = matched_fields[0]
        primary_val = match_values.get(primary_field, "")
        group_leads = [by_id[lid] for lid in member_ids]
        result.append(
            {
                "field": primary_field,
                "fields": matched_fields,
                "value": primary_val,
                "match_values": match_values,
                "target_lead_id": member_ids[0],
                "source_lead_id": member_ids[1],
                "source_lead_ids": member_ids[1:],
                "lead_ids": member_ids,
                "count": len(member_ids),
                "leads": group_leads,
            }
        )
    return result


_RECIPIENT_STATUS_PRIORITY = {
    "replied": 5,
    "completed": 4,
    "in_progress": 3,
    "pending": 2,
    "failed": 1,
}


def _merge_campaign_recipients_for_leads(
    conn, source_id: int, target_id: int, now: str
) -> None:
    src_rows = [
        as_dict(r)
        for r in conn.execute(
            "SELECT * FROM campaign_recipients WHERE lead_id = ? ORDER BY id ASC",
            (source_id,),
        ).fetchall()
    ]
    for src_rec in src_rows:
        cid = int(src_rec["campaign_id"])
        tgt_row = conn.execute(
            "SELECT * FROM campaign_recipients WHERE campaign_id = ? AND lead_id = ? ORDER BY id ASC LIMIT 1",
            (cid, target_id),
        ).fetchone()
        if tgt_row is None:
            conn.execute(
                "UPDATE campaign_recipients SET lead_id = ?, updated_at = ? WHERE id = ?",
                (target_id, now, int(src_rec["id"])),
            )
            continue

        tgt_rec = as_dict(tgt_row)
        tgt_prio = _RECIPIENT_STATUS_PRIORITY.get(str(tgt_rec.get("status") or "pending"), 0)
        src_prio = _RECIPIENT_STATUS_PRIORITY.get(str(src_rec.get("status") or "pending"), 0)
        merged_status = (
            src_rec["status"] if src_prio > tgt_prio else tgt_rec["status"]
        )
        merged_step = max(
            int(tgt_rec.get("current_step") or 0),
            int(src_rec.get("current_step") or 0),
        )
        rec_updates: dict[str, object] = {
            "status": merged_status,
            "current_step": merged_step,
        }
        for col in (
            "assigned_account_id",
            "telegram_user_id",
            "username",
            "name",
            "phone",
            "company",
            "note",
            "website",
            "category",
            "their_angle",
            "our_angle",
            "hook",
            "step1_text",
            "step2_text",
            "step3_text",
            "extra_json",
            "last_sent_at",
            "error_text",
        ):
            t_val = tgt_rec.get(col)
            s_val = src_rec.get(col)
            t_empty = t_val is None or (isinstance(t_val, str) and not t_val.strip())
            s_empty = s_val is None or (isinstance(s_val, str) and not s_val.strip())
            if t_empty and not s_empty:
                rec_updates[col] = s_val
            elif col == "last_sent_at" and not t_empty and not s_empty:
                if str(s_val) > str(t_val):
                    rec_updates[col] = s_val

        assigns = ", ".join(f"{k} = ?" for k in rec_updates)
        conn.execute(
            f"UPDATE campaign_recipients SET {assigns}, updated_at = ? WHERE id = ?",
            [*rec_updates.values(), now, int(tgt_rec["id"])],
        )
        conn.execute(
            "DELETE FROM campaign_recipients WHERE id = ?",
            (int(src_rec["id"]),),
        )


def merge_leads(conn, source_lead_id: int, target_lead_id: int) -> dict:
    _ensure_lead_amount_columns(conn)
    source_id = int(source_lead_id)
    target_id = int(target_lead_id)
    if source_id == target_id:
        raise ValueError("Нельзя слить карточку саму с собой")

    source_row = conn.execute("SELECT * FROM leads WHERE id = ?", (source_id,)).fetchone()
    target_row = conn.execute("SELECT * FROM leads WHERE id = ?", (target_id,)).fetchone()
    if source_row is None or target_row is None:
        raise LookupError("lead")

    source = as_dict(source_row)
    target = as_dict(target_row)
    now = utc_now()

    # 1. Transfer notes, tasks, reminders, dialogs, campaign_recipients, bot_seen_updates
    conn.execute(
        "UPDATE notes SET lead_id = ?, updated_at = ? WHERE lead_id = ?",
        (target_id, now, source_id),
    )
    # Preserve inline leads.note if both leads have notes or if stored notes exist on target
    src_inline_note = (source.get("note") or "").strip()
    tgt_inline_note = (target.get("note") or "").strip()
    existing_note_bodies = {
        str(r["body"]).strip()
        for r in conn.execute(
            "SELECT body FROM notes WHERE lead_id = ?", (target_id,)
        ).fetchall()
        if r["body"]
    }
    if existing_note_bodies:
        for inline_body in (tgt_inline_note, src_inline_note):
            if inline_body and inline_body not in existing_note_bodies:
                conn.execute(
                    """
                    INSERT INTO notes (lead_id, body, source, created_at, updated_at)
                    VALUES (?, ?, 'manual', ?, ?)
                    """,
                    (target_id, inline_body, now, now),
                )
                existing_note_bodies.add(inline_body)
    elif tgt_inline_note and src_inline_note and tgt_inline_note != src_inline_note:
        for inline_body in (tgt_inline_note, src_inline_note):
            if inline_body not in existing_note_bodies:
                conn.execute(
                    """
                    INSERT INTO notes (lead_id, body, source, created_at, updated_at)
                    VALUES (?, ?, 'manual', ?, ?)
                    """,
                    (target_id, inline_body, now, now),
                )
                existing_note_bodies.add(inline_body)

    conn.execute(
        "UPDATE tasks SET lead_id = ?, updated_at = ? WHERE lead_id = ?",
        (target_id, now, source_id),
    )
    conn.execute(
        "UPDATE reminders SET lead_id = ? WHERE lead_id = ?",
        (target_id, source_id),
    )
    conn.execute(
        "UPDATE dialogs SET lead_id = ?, updated_at = ? WHERE lead_id = ?",
        (target_id, now, source_id),
    )
    if source.get("dialog_id"):
        conn.execute(
            "UPDATE dialogs SET lead_id = ?, updated_at = ? WHERE id = ? AND (lead_id IS NULL OR lead_id = ?)",
            (target_id, now, int(source["dialog_id"]), source_id),
        )
    _merge_campaign_recipients_for_leads(conn, source_id, target_id, now)
    conn.execute(
        "UPDATE bot_seen_updates SET lead_id = ? WHERE lead_id = ?",
        (target_id, source_id),
    )
    if _has_table(conn, "lead_events"):
        conn.execute(
            "UPDATE lead_events SET lead_id = ? WHERE lead_id = ?",
            (target_id, source_id),
        )
    if _has_table(conn, "calendar_events"):
        conn.execute(
            "UPDATE calendar_events SET lead_id = ? WHERE lead_id = ?",
            (target_id, source_id),
        )

    # 2. Transfer property_values (respecting UNIQUE(property_id, lead_id))
    src_props = conn.execute(
        "SELECT * FROM property_values WHERE lead_id = ?",
        (source_id,),
    ).fetchall()
    for sp in src_props:
        prop_id = int(sp["property_id"])
        tgt_prop = conn.execute(
            "SELECT * FROM property_values WHERE property_id = ? AND lead_id = ?",
            (prop_id, target_id),
        ).fetchone()
        if tgt_prop is None:
            conn.execute(
                "UPDATE property_values SET lead_id = ?, updated_at = ? WHERE id = ?",
                (target_id, now, int(sp["id"])),
            )
        else:
            tgt_has_val = (
                tgt_prop["value_text"] is not None
                and str(tgt_prop["value_text"]).strip() != ""
            ) or (tgt_prop["value_int"] is not None)
            src_has_val = (
                sp["value_text"] is not None and str(sp["value_text"]).strip() != ""
            ) or (sp["value_int"] is not None)
            if not tgt_has_val and src_has_val:
                conn.execute(
                    """
                    UPDATE property_values
                    SET value_text = ?, value_int = ?, currency = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        sp["value_text"],
                        sp["value_int"],
                        sp["currency"],
                        now,
                        int(tgt_prop["id"]),
                    ),
                )
            conn.execute("DELETE FROM property_values WHERE id = ?", (int(sp["id"]),))

    # 3. Compute fields to backfill on target from source
    updates: dict = {}
    for col in (
        "name",
        "username",
        "phone",
        "telegram_user_id",
        "account_id",
        "email",
        "url",
        "description",
        "note",
        "next_step",
        "folder_id",
        "dialog_id",
        "company",
        "niche",
        "offer_type",
        "offer_details",
        "lead_source",
        "next_follow_up",
        "last_contacted",
        "airtable_record_id",
        "airtable_status",
        "airtable_synced_at",
    ):
        t_val = target.get(col)
        s_val = source.get(col)
        if col == "offer_type":
            t_empty = not _parse_offer_type(t_val)
            s_empty = not _parse_offer_type(s_val)
            if t_empty and not s_empty:
                updates[col] = _serialize_offer_type(s_val)
            continue
        t_empty = t_val is None or (isinstance(t_val, str) and not t_val.strip())
        s_empty = s_val is None or (isinstance(s_val, str) and not s_val.strip())
        if col == "telegram_user_id":
            if _is_synthetic_tg_id(target_id, t_val):
                t_empty = True
            if _is_synthetic_tg_id(source_id, s_val):
                s_empty = True
        if t_empty and not s_empty:
            updates[col] = s_val

    t_amt = int(target.get("amount") or 0)
    s_amt = int(source.get("amount") or 0)
    if t_amt == 0 and s_amt != 0:
        updates["amount"] = s_amt
        if source.get("currency") and (
            not target.get("currency") or target.get("currency") == "USD"
        ):
            updates["currency"] = source["currency"]

    if int(target.get("monthly_value") or 0) == 0 and int(source.get("monthly_value") or 0) > 0:
        updates["monthly_value"] = int(source.get("monthly_value") or 0)

    if not target.get("dialog_id") and "dialog_id" not in updates:
        dlg_row = conn.execute(
            "SELECT id FROM dialogs WHERE lead_id = ? ORDER BY last_message_at DESC, id DESC LIMIT 1",
            (target_id,),
        ).fetchone()
        if dlg_row is not None:
            updates["dialog_id"] = int(dlg_row["id"])

    # 4. Clear airtable_record_id and delete source lead BEFORE updating target to avoid UNIQUE constraints
    conn.execute("UPDATE leads SET airtable_record_id = NULL WHERE id = ?", (source_id,))
    conn.execute("DELETE FROM leads WHERE id = ?", (source_id,))

    # 5. Update target lead safely without violating UNIQUE(account_id, telegram_user_id)
    if updates:
        new_acc = updates.get("account_id", target.get("account_id"))
        new_tg = updates.get("telegram_user_id", target.get("telegram_user_id"))
        if new_tg is not None:
            conflict = conn.execute(
                "SELECT id FROM leads WHERE id != ? AND account_id IS ? AND telegram_user_id = ?",
                (target_id, new_acc, new_tg),
            ).fetchone()
            if conflict is not None:
                if "telegram_user_id" in updates and "account_id" not in updates:
                    updates.pop("telegram_user_id", None)
                elif "account_id" in updates and "telegram_user_id" not in updates:
                    updates.pop("account_id", None)
                else:
                    # Both were in updates; check if keeping target's original account_id avoids conflict
                    alt_conflict = conn.execute(
                        "SELECT id FROM leads WHERE id != ? AND account_id IS ? AND telegram_user_id = ?",
                        (target_id, target.get("account_id"), new_tg),
                    ).fetchone()
                    if alt_conflict is None:
                        updates.pop("account_id", None)
                    else:
                        updates.pop("telegram_user_id", None)

        if "folder_id" in updates and updates["folder_id"] is not None:
            merged_account_id = updates.get("account_id", target.get("account_id"))
            f_row = conn.execute(
                "SELECT account_id FROM folders WHERE id = ?",
                (int(updates["folder_id"]),),
            ).fetchone()
            if (
                f_row is None
                or merged_account_id is None
                or int(f_row["account_id"]) != int(merged_account_id)
            ):
                updates.pop("folder_id", None)

    if updates:
        assigns = ", ".join(f"{k} = ?" for k in updates)
        vals = [*updates.values(), now, target_id]
        conn.execute(f"UPDATE leads SET {assigns}, updated_at = ? WHERE id = ?", vals)
    else:
        conn.execute("UPDATE leads SET updated_at = ? WHERE id = ?", (now, target_id))

    source_label = (
        source.get("name")
        or (f"@{source['username']}" if source.get("username") else None)
        or source.get("phone")
    )
    event_title = (
        f"Объединён дубль #{source_id} ({source_label})"
        if source_label
        else f"Объединён дубль #{source_id}"
    )
    record_lead_event(
        conn,
        target_id,
        "merged",
        event_title,
        {"source_lead_id": source_id, "target_lead_id": target_id},
        created_at=now,
    )
    conn.commit()

    card = lead_card(conn, target_id)
    card["ok"] = True
    card["merged_from_id"] = source_id
    card["source_lead_id"] = source_id
    card["target_lead_id"] = target_id
    return card


def export_leads_csv(
    conn,
    q: str = "",
    status: str | None = None,
    folder_id: int | None = None,
    provider: str | None = None,
) -> str:
    import csv
    import io
    from app.properties import list_property_defs

    _ensure_lead_amount_columns(conn)
    leads = search_leads(
        conn,
        q=q,
        status=status or None,
        folder_id=folder_id,
        provider=provider or None,
    )
    prop_defs = list_property_defs(conn, "lead")

    prop_map: dict[tuple[int, int], dict] = {}
    if leads and prop_defs:
        lids = [int(l["id"]) for l in leads]
        for chunk in _iter_chunks(lids):
            ph = ",".join("?" for _ in chunk)
            for pv in conn.execute(
                f"SELECT * FROM property_values WHERE lead_id IN ({ph})",
                chunk,
            ).fetchall():
                prop_map[(int(pv["lead_id"]), int(pv["property_id"]))] = as_dict(pv)

    base_columns = [
        "id",
        "name",
        "username",
        "phone",
        "telegram_user_id",
        "provider",
        "status",
        "amount",
        "currency",
        "email",
        "url",
        "description",
        "note",
        "next_step",
        "folder_id",
        "folder_name",
        "account_id",
        "account_phone",
        "account_name",
        "account_username",
        "sent_account_username",
        "campaign_status",
        "campaign_step",
        "last_sent_at",
        "last_message_at",
        "created_at",
        "updated_at",
    ]

    custom_cols: list[tuple[int, str]] = []
    used_headers = set(base_columns)
    for pdef in prop_defs:
        col_name = str(pdef["name"]).strip()
        if not col_name or col_name in used_headers:
            col_name = f"prop_{pdef['key']}"
        used_headers.add(col_name)
        custom_cols.append((int(pdef["id"]), col_name))

    headers = [*base_columns, *(col_name for _, col_name in custom_cols)]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, lineterminator="\n")
    writer.writeheader()

    for lead in leads:
        lid = int(lead["id"])
        row_dict: dict[str, object] = {}
        for col in base_columns:
            if col == "folder_name":
                val = _folder_title(conn, lead.get("folder_id"))
            elif col == "amount":
                val = int(lead.get("amount") or 0)
            elif col == "currency":
                val = lead.get("currency") or "USD"
            else:
                val = lead.get(col)
            row_dict[col] = "" if val is None else val

        for prop_id, col_name in custom_cols:
            pv = prop_map.get((lid, prop_id))
            if pv is None:
                row_dict[col_name] = ""
            elif pv.get("value_text") is not None:
                row_dict[col_name] = pv["value_text"]
            elif pv.get("value_int") is not None:
                row_dict[col_name] = pv["value_int"]
            else:
                row_dict[col_name] = ""

        writer.writerow(row_dict)

    return buf.getvalue()


def _parse_extra_profile_json(raw: object) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


_SQL_NORM_PHONE_EXPR = (
    "substr(replace(replace(replace(replace(replace(replace(COALESCE({col}, ''), '+', ''), ' ', ''), '-', ''), '(', ''), ')', ''), '.', ''), -15)"
)


def _norm_phone_15(raw: object) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    return digits[-15:] if len(digits) >= 7 else ""


def upsert_peer_profile(
    conn: sqlite3.Connection,
    account_id: int,
    peer_id: int,
    profile: dict,
) -> dict:
    now = utc_now()
    clean_uname = str(profile.get("username") or "").strip().lstrip("@") or None
    first_name = str(profile.get("first_name") or "").strip() or None
    last_name = str(profile.get("last_name") or "").strip() or None
    phone = str(profile.get("phone") or "").strip() or None
    bio = str(profile.get("bio") or "").strip() or None
    status_text = str(profile.get("status_text") or "").strip() or None
    is_premium = 1 if profile.get("is_premium") else 0
    is_verified = 1 if profile.get("is_verified") else 0
    is_scam = 1 if profile.get("is_scam") else 0
    is_fake = 1 if profile.get("is_fake") else 0
    is_bot = 1 if profile.get("is_bot") else 0
    common_chats_count = int(profile.get("common_chats_count") or 0)
    personal_channel = str(profile.get("personal_channel") or "").strip() or None
    conn.execute(
        """
        INSERT INTO peer_profiles (
            account_id, peer_id, username, first_name, last_name, phone, bio,
            status_text, is_premium, is_verified, is_scam, is_fake, is_bot,
            common_chats_count, personal_channel, fetched_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, peer_id) DO UPDATE SET
            username = COALESCE(excluded.username, peer_profiles.username),
            first_name = COALESCE(excluded.first_name, peer_profiles.first_name),
            last_name = COALESCE(excluded.last_name, peer_profiles.last_name),
            phone = COALESCE(excluded.phone, peer_profiles.phone),
            bio = excluded.bio,
            status_text = excluded.status_text,
            is_premium = excluded.is_premium,
            is_verified = excluded.is_verified,
            is_scam = excluded.is_scam,
            is_fake = excluded.is_fake,
            is_bot = excluded.is_bot,
            common_chats_count = excluded.common_chats_count,
            personal_channel = excluded.personal_channel,
            fetched_at = excluded.fetched_at,
            updated_at = excluded.updated_at
        """,
        (
            int(account_id),
            int(peer_id),
            clean_uname,
            first_name,
            last_name,
            phone,
            bio,
            status_text,
            is_premium,
            is_verified,
            is_scam,
            is_fake,
            is_bot,
            common_chats_count,
            personal_channel,
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM peer_profiles WHERE account_id = ? AND peer_id = ?",
        (int(account_id), int(peer_id)),
    ).fetchone()
    return as_dict(row) or {}


def get_cached_peer_profile(
    conn: sqlite3.Connection,
    *,
    account_id: int | None = None,
    peer_id: int | None = None,
    username: str | None = None,
) -> dict | None:
    if peer_id is not None and account_id is not None:
        row = conn.execute(
            "SELECT * FROM peer_profiles WHERE account_id = ? AND peer_id = ? LIMIT 1",
            (int(account_id), int(peer_id)),
        ).fetchone()
        if row is not None:
            return as_dict(row)
    if peer_id is not None:
        row = conn.execute(
            "SELECT * FROM peer_profiles WHERE peer_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1",
            (int(peer_id),),
        ).fetchone()
        if row is not None:
            return as_dict(row)
    clean_u = _clean_username_lookup(username)
    if clean_u:
        row = conn.execute(
            f"SELECT * FROM peer_profiles WHERE username IS NOT NULL AND {_sql_norm_uname_expr('username')} = ? ORDER BY updated_at DESC, id DESC LIMIT 1",
            (clean_u,),
        ).fetchone()
        if row is not None:
            return as_dict(row)
    return None


def get_client_full_profile(
    conn: sqlite3.Connection,
    *,
    lead_id: int | None = None,
    dialog_id: int | None = None,
) -> dict:
    """Assemble full CRM + Telegram dossier for either a lead or an inbox dialog."""
    primary_dialog: dict | None = None
    if dialog_id is not None:
        drow = conn.execute(
            """
            SELECT d.*,
                   COALESCE(d.provider, a.provider, 'telegram') AS provider,
                   a.telegram_username AS account_username,
                   COALESCE(a.telegram_name, a.telegram_username, a.phone) AS account_name,
                   COALESCE(a.health, 'active') AS account_health,
                   a.status AS account_status,
                   a.session_path AS account_session_path
            FROM dialogs d
            JOIN accounts a ON a.id = d.account_id
            WHERE d.id = ?
            """,
            (int(dialog_id),),
        ).fetchone()
        if drow is None:
            raise LookupError("dialog")
        primary_dialog = as_dict(drow)
        primary_dialog["account_username"] = clean_tg_username(primary_dialog.get("account_username")) or None
        if lead_id is None and primary_dialog.get("lead_id") is not None:
            lead_id = int(primary_dialog["lead_id"])

    resolved_lead: dict | None = None
    if lead_id is not None:
        try:
            resolved_lead = lead_card(conn, int(lead_id))
        except LookupError:
            if primary_dialog is None:
                raise
            resolved_lead = None

    if resolved_lead is None and primary_dialog is not None:
        tg_id = primary_dialog.get("peer_id")
        uname = _clean_username_lookup(primary_dialog.get("username"))
        ph = str(primary_dialog.get("phone") or "").strip()
        p_dig = _norm_phone_15(ph)
        clauses = ["dialog_id = ?"]
        params: list = [int(primary_dialog["id"])]
        if tg_id is not None:
            clauses.append("telegram_user_id = ?")
            params.append(int(tg_id))
        if uname:
            clauses.append(f"(username IS NOT NULL AND {_sql_norm_uname_expr('username')} = ?)")
            params.append(uname)
        if ph:
            clauses.append("phone = ?")
            params.append(ph)
        if p_dig:
            clauses.append(f"(phone IS NOT NULL AND {_SQL_NORM_PHONE_EXPR.format(col='phone')} = ?)")
            params.append(p_dig)
        lrow = conn.execute(
            f"SELECT id FROM leads WHERE {' OR '.join(clauses)} ORDER BY id DESC LIMIT 1",
            params,
        ).fetchone()
        if lrow is not None:
            resolved_lead = lead_card(conn, int(lrow["id"]))

    if resolved_lead is None and primary_dialog is None:
        raise LookupError("profile")

    eff_lid = int(resolved_lead["id"]) if resolved_lead is not None else None
    eff_peer_id = (
        primary_dialog.get("peer_id")
        if primary_dialog is not None and primary_dialog.get("peer_id") is not None
        else (resolved_lead.get("telegram_user_id") if resolved_lead is not None else None)
    )
    eff_uname = _clean_username(
        (primary_dialog.get("username") if primary_dialog else None)
        or (resolved_lead.get("username") if resolved_lead else None)
    ) or ""
    eff_phone = str(
        (primary_dialog.get("phone") if primary_dialog else None)
        or (resolved_lead.get("phone") if resolved_lead else None)
        or ""
    ).strip()
    eff_pdig = _norm_phone_15(eff_phone)
    eff_acc_id = (
        primary_dialog.get("account_id")
        if primary_dialog is not None
        else (resolved_lead.get("account_id") if resolved_lead is not None else None)
    )

    dlg_clauses = []
    dlg_params: list = []
    if primary_dialog is not None:
        dlg_clauses.append("d.id = ?")
        dlg_params.append(int(primary_dialog["id"]))
    if eff_lid is not None:
        dlg_clauses.append("d.lead_id = ?")
        dlg_params.append(eff_lid)
    if eff_peer_id is not None:
        dlg_clauses.append("(d.peer_type = 'user' AND d.peer_id = ?)")
        dlg_params.append(int(eff_peer_id))
    if eff_uname:
        dlg_clauses.append(f"(d.peer_type = 'user' AND d.username IS NOT NULL AND {_sql_norm_uname_expr('d.username')} = ?)")
        dlg_params.append(eff_uname.lower())
    if eff_pdig:
        dlg_clauses.append(
            f"(d.peer_type = 'user' AND d.phone IS NOT NULL AND {_SQL_NORM_PHONE_EXPR.format(col='d.phone')} = ?)"
        )
        dlg_params.append(eff_pdig)

    client_dialogs: list[dict] = []
    if dlg_clauses:
        rows = conn.execute(
            f"""
            SELECT d.*,
                   COALESCE(d.provider, a.provider, 'telegram') AS provider,
                   a.telegram_username AS account_username,
                   COALESCE(a.telegram_name, a.telegram_username, a.phone) AS account_name,
                   COALESCE(a.health, 'active') AS account_health,
                   a.status AS account_status,
                   a.session_path AS account_session_path,
                   (SELECT COUNT(*) FROM messages m WHERE m.dialog_id = d.id) AS msg_count,
                   (SELECT COUNT(*) FROM messages m WHERE m.dialog_id = d.id AND m.direction = 'in') AS in_count,
                   (SELECT COUNT(*) FROM messages m WHERE m.dialog_id = d.id AND m.direction = 'out') AS out_count
            FROM dialogs d
            JOIN accounts a ON a.id = d.account_id
            WHERE {' OR '.join(dlg_clauses)}
            ORDER BY (d.last_message_at IS NULL), REPLACE(COALESCE(d.last_message_at, ''), ' ', 'T') DESC, d.id DESC
            """,
            dlg_params,
        ).fetchall()
        seen_dids: set[int] = set()
        for r in rows:
            d = as_dict(r)
            did = int(d["id"])
            if did in seen_dids:
                continue
            seen_dids.add(did)
            d["account_username"] = clean_tg_username(d.get("account_username")) or None
            if eff_peer_id is None and d.get("peer_id") is not None:
                eff_peer_id = int(d["peer_id"])
            if not eff_uname and d.get("username"):
                eff_uname = _clean_username(d["username"]) or ""
            client_dialogs.append(d)

    if primary_dialog is None and client_dialogs:
        primary_dialog = client_dialogs[0]
        if eff_acc_id is None:
            eff_acc_id = primary_dialog.get("account_id")

    cached_tg = get_cached_peer_profile(
        conn,
        account_id=int(eff_acc_id) if eff_acc_id is not None else None,
        peer_id=int(eff_peer_id) if eff_peer_id is not None else None,
        username=eff_uname or None,
    )

    rec_clauses = []
    rec_params: list = []
    if eff_lid is not None:
        rec_clauses.append("cr.lead_id = ?")
        rec_params.append(eff_lid)
    if eff_peer_id is not None:
        rec_clauses.append("cr.telegram_user_id = ?")
        rec_params.append(int(eff_peer_id))
    if eff_uname:
        rec_clauses.append(f"(cr.username IS NOT NULL AND {_sql_norm_uname_expr('cr.username')} = ?)")
        rec_params.append(eff_uname.lower())
    if eff_pdig:
        rec_clauses.append(
            f"(cr.phone IS NOT NULL AND {_SQL_NORM_PHONE_EXPR.format(col='cr.phone')} = ?)"
        )
        rec_params.append(eff_pdig)

    outreach_rows: list[dict] = []
    if rec_clauses:
        for rr in conn.execute(
            f"""
            SELECT cr.*,
                   c.name AS campaign_name,
                   c.status AS campaign_status,
                   sa.telegram_username AS sent_account_username,
                   COALESCE(sa.telegram_name, sa.telegram_username, sa.phone) AS sent_account_name
            FROM campaign_recipients cr
            LEFT JOIN campaigns c ON c.id = cr.campaign_id
            LEFT JOIN accounts sa ON sa.id = COALESCE(cr.sent_account_id, cr.assigned_account_id)
            WHERE {' OR '.join(rec_clauses)}
            ORDER BY (cr.last_sent_at IS NULL), cr.last_sent_at DESC, cr.id DESC
            """,
            rec_params,
        ).fetchall():
            rd = as_dict(rr)
            rd["sent_account_username"] = clean_tg_username(rd.get("sent_account_username")) or None
            if (
                not rd.get("sent_account_username")
                and client_dialogs
                and (
                    int(rd.get("current_step") or 0) >= 1
                    or bool(rd.get("last_sent_at"))
                    or str(rd.get("status") or "").strip().lower() in ("in_progress", "completed", "replied")
                )
            ):
                fallback_dlg = client_dialogs[0]
                rd["sent_account_username"] = clean_tg_username(fallback_dlg.get("account_username")) or None
                if not rd.get("sent_account_name"):
                    rd["sent_account_name"] = fallback_dlg.get("account_name")
            rd["extra"] = _parse_extra_profile_json(rd.get("extra_json"))
            outreach_rows.append(rd)

    recent_messages: list[dict] = []
    latest_msg_by_dlg: dict[int, tuple[str, str, str]] = {}
    latest_in_key_by_dlg: dict[int, tuple[str, int]] = {}
    has_read_outbox = _dialogs_has_read_outbox_col(conn)
    outbox_max_by_dlg: dict[int, int] = {
        int(d["id"]): (int(d.get("read_outbox_max_id") or 0) if has_read_outbox else 0)
        for d in client_dialogs
        if d.get("id") is not None
    }
    dlg_ids = [int(d["id"]) for d in client_dialogs]
    if dlg_ids:
        ph_ids = ",".join("?" for _ in dlg_ids)
        for mr in conn.execute(
            f"""
            SELECT m.*, d.account_id, a.telegram_username AS account_username,
                   COALESCE(a.telegram_name, a.telegram_username, a.phone) AS account_name
            FROM messages m
            JOIN dialogs d ON d.id = m.dialog_id
            JOIN accounts a ON a.id = d.account_id
            WHERE m.dialog_id IN ({ph_ids})
            ORDER BY REPLACE(COALESCE(m.sent_at, ''), ' ', 'T') DESC, m.id DESC
            LIMIT 15
            """,
            dlg_ids,
        ).fetchall():
            md = as_dict(mr)
            md["account_username"] = clean_tg_username(md.get("account_username")) or None
            recent_messages.append(md)
        for lr in conn.execute(
            f"""
            SELECT id, dialog_id, direction, sent_at, text
            FROM messages
            WHERE dialog_id IN ({ph_ids})
            ORDER BY REPLACE(COALESCE(sent_at, ''), ' ', 'T') DESC, id DESC
            """,
            dlg_ids,
        ).fetchall():
            did_val = int(lr["dialog_id"])
            ts_val = _norm_ts(lr["sent_at"])
            txt_val = str(lr["text"] or "").strip()
            dir_val = str(lr["direction"] or "")
            prev_pair = latest_msg_by_dlg.get(did_val)
            if prev_pair is None or ts_val > prev_pair[0]:
                latest_msg_by_dlg[did_val] = (ts_val, txt_val, dir_val)
            if dir_val == "in":
                in_key = (ts_val, int(lr["id"] or 0))
                prev_in_key = latest_in_key_by_dlg.get(did_val)
                if prev_in_key is None or in_key > prev_in_key:
                    latest_in_key_by_dlg[did_val] = in_key

    extra_in = 0
    extra_out = 0
    for d in client_dialogs:
        did_val = int(d["id"])
        snap_preview = str(d.get("last_message_preview") or "").strip()
        snap_at = str(d.get("last_message_at") or "").strip()
        max_ts, max_txt, max_dir = latest_msg_by_dlg.get(did_val, ("", "", ""))
        if is_newer_dialog_snapshot_unbacked(
            snap_preview,
            snap_at,
            d.get("last_from_peer"),
            max_txt,
            max_ts,
            max_dir,
        ):
            snap_dir = "in" if int(d.get("last_from_peer") or 0) else "out"
            recent_messages.append(
                {
                    "id": -did_val,
                    "dialog_id": did_val,
                    "telegram_message_id": None,
                    "direction": snap_dir,
                    "text": str(d.get("last_message_preview") or ""),
                    "sent_at": snap_at,
                    "is_snapshot_preview": True,
                    "media_url": None,
                    "media_type": None,
                    "account_id": d.get("account_id"),
                    "account_username": clean_tg_username(d.get("account_username")) or None,
                    "account_name": d.get("account_name"),
                }
            )
            if snap_dir == "in":
                extra_in += 1
                snap_in_key = (_norm_ts(snap_at), 10**18)
                prev_in_key = latest_in_key_by_dlg.get(did_val)
                if prev_in_key is None or snap_in_key > prev_in_key:
                    latest_in_key_by_dlg[did_val] = snap_in_key
            else:
                extra_out += 1
    if recent_messages:
        recent_messages.sort(
            key=lambda m: (_norm_ts(m.get("sent_at")), int(m.get("id") or 0)),
            reverse=True,
        )
        recent_messages = recent_messages[:15]
        for m in recent_messages:
            if str(m.get("direction") or "") == "out":
                did_val = int(m.get("dialog_id") or 0)
                outbox_max = outbox_max_by_dlg.get(did_val, 0)
                tg_id_val = int(m.get("telegram_message_id") or 0)
                read_by_outbox = bool(
                    outbox_max > 0 and tg_id_val > 0 and tg_id_val <= outbox_max
                )
                msg_key = (
                    _norm_ts(m.get("sent_at")),
                    10**18 if m.get("is_snapshot_preview") else int(m.get("id") or 0),
                )
                latest_in_key = latest_in_key_by_dlg.get(did_val)
                read_by_later_reply = bool(
                    latest_in_key is not None and latest_in_key > msg_key
                )
                m["is_read"] = bool(
                    m.get("read_at") or read_by_outbox or read_by_later_reply
                )
            else:
                m["is_read"] = False

    reminders: list[dict] = []
    if eff_lid is not None:
        reminders = [
            as_dict(r)
            for r in conn.execute(
                "SELECT * FROM reminders WHERE lead_id = ? ORDER BY done_at IS NOT NULL, due_at ASC, id DESC",
                (eff_lid,),
            ).fetchall()
        ]

    display_name = (
        (
            f"{cached_tg.get('first_name') or ''} {cached_tg.get('last_name') or ''}".strip()
            if cached_tg
            else ""
        )
        or (resolved_lead.get("name") if resolved_lead else None)
        or (primary_dialog.get("title") if primary_dialog else None)
        or (outreach_rows[0].get("name") if outreach_rows else None)
        or (f"@{eff_uname}" if eff_uname else None)
        or eff_phone
        or "Клиент"
    )
    final_uname = (
        (cached_tg.get("username") if cached_tg else None)
        or eff_uname
        or (outreach_rows[0].get("username") if outreach_rows else None)
    )
    clean_final_uname = _clean_username(final_uname)
    final_phone = (
        (cached_tg.get("phone") if cached_tg else None)
        or eff_phone
        or (outreach_rows[0].get("phone") if outreach_rows else None)
        or None
    )
    provider = str(
        (primary_dialog.get("provider") if primary_dialog else None)
        or (resolved_lead.get("provider") if resolved_lead else None)
        or "telegram"
    ).strip().lower()

    telegram_profile = {
        "peer_id": int(eff_peer_id) if eff_peer_id is not None else None,
        "account_id": int(eff_acc_id) if eff_acc_id is not None else None,
        "username": clean_final_uname,
        "tg_url": f"https://t.me/{clean_final_uname}" if (clean_final_uname and provider != "whatsapp") else None,
        "first_name": cached_tg.get("first_name") if cached_tg else None,
        "last_name": cached_tg.get("last_name") if cached_tg else None,
        "full_name": display_name,
        "phone": final_phone,
        "provider": provider,
        "avatar_url": f"/api/dialogs/{primary_dialog['id']}/avatar" if primary_dialog else None,
        "bio": cached_tg.get("bio") if cached_tg else None,
        "status_text": cached_tg.get("status_text") if cached_tg else None,
        "is_premium": bool(cached_tg.get("is_premium")) if cached_tg else False,
        "is_verified": bool(cached_tg.get("is_verified")) if cached_tg else False,
        "is_scam": bool(cached_tg.get("is_scam")) if cached_tg else False,
        "is_fake": bool(cached_tg.get("is_fake")) if cached_tg else False,
        "common_chats_count": int(cached_tg.get("common_chats_count") or 0) if cached_tg else 0,
        "personal_channel": cached_tg.get("personal_channel") if cached_tg else None,
        "fetched_at": cached_tg.get("fetched_at") if cached_tg else None,
        "source": "telegram_cached" if cached_tg else "crm_only",
    }

    total_messages = sum(int(d.get("msg_count") or 0) for d in client_dialogs) + extra_in + extra_out
    in_messages = sum(int(d.get("in_count") or 0) for d in client_dialogs) + extra_in
    out_messages = sum(int(d.get("out_count") or 0) for d in client_dialogs) + extra_out
    msg_dates = [str(m.get("sent_at") or "") for m in recent_messages if m.get("sent_at")]
    if dlg_ids:
        ph_ids = ",".join("?" for _ in dlg_ids)
        agg_row = conn.execute(
            f"SELECT MIN(REPLACE(COALESCE(sent_at, ''), ' ', 'T')) AS min_at, MAX(REPLACE(COALESCE(sent_at, ''), ' ', 'T')) AS max_at FROM messages WHERE dialog_id IN ({ph_ids})",
            dlg_ids,
        ).fetchone()
        if agg_row is not None:
            if agg_row["min_at"]:
                msg_dates.append(str(agg_row["min_at"]))
            if agg_row["max_at"]:
                msg_dates.append(str(agg_row["max_at"]))
    for d in client_dialogs:
        if d.get("last_message_at"):
            msg_dates.append(str(d["last_message_at"]))

    return {
        "lead": resolved_lead,
        "primary_dialog_id": int(primary_dialog["id"]) if primary_dialog else None,
        "telegram_profile": telegram_profile,
        "outreach": outreach_rows,
        "dialogs": client_dialogs,
        "recent_messages": recent_messages,
        "reminders": reminders,
        "stats": {
            "total_dialogs": len(client_dialogs),
            "total_messages": total_messages,
            "in_messages": in_messages,
            "out_messages": out_messages,
            "campaigns_count": len(outreach_rows),
            "first_contact_at": min(msg_dates, key=_norm_ts) if msg_dates else None,
            "last_contact_at": max(msg_dates, key=_norm_ts) if msg_dates else None,
        },
    }

