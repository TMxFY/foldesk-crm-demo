#!/usr/bin/env python3
"""Delete unread old campaign #5 TG messages and unlock unread #5 contacts in #27.

Strict scope & safety invariants:
- Targets ONLY recipients in campaign_id (default 27) with current_step=0 and
  error_text LIKE 'Пропущен дубль%' whose ONLY prior contacted campaign is
  prior_campaign_id (default 5) and who have 0 replies and 0 read signals in DB.
- Never touches personal accounts (only access_scope='workspace' & health='active').
- Never connects to frozen/unauthorized/banned accounts.
- Performs live Telegram check (GetMessages + GetPeerDialogsRequest) before
  revoke-deleting prior outgoing messages; skips any contact with a live reply
  or live read receipt.
- Never deletes DB entities (only soft-deletes old outbox messages via
  deleted_at/deleted_by and updates campaign_recipients status/extra_json).
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from app.db import DEFAULT_DB, as_dict, connect, safe_int, utc_now  # noqa: E402
from app.inbox import _is_synthetic_peer_id  # noqa: E402
from app.telegram_gateway import (  # noqa: E402
    TelethonGateway,
    _classify_session_error,
    build_nodemaven_proxy_url,
    deterministic_device_profile,
)

logger = logging.getLogger(__name__)

_STOP_LEAD_STATUSES = {
    "won",
    "lost",
    "call_booked",
    "replied",
    "talking",
    "do_not_contact",
    "dnc",
}
_DEFAULT_CUTOFF_DATE = "2026-12-11"
_RPC_TIMEOUT_SEC = 15.0


def _norm_username(raw: Any) -> str:
    return str(raw or "").strip().lstrip("@").lower()


def _norm_phone_digits(raw: Any) -> str:
    digits = re.sub(r"\D+", "", str(raw or ""))
    return digits if len(digits) >= 7 else ""


def _parse_extra_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError as exc:
            logger.debug("Invalid extra_json: %s", exc)
    return {}


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    return str(val or "").strip().lower() in ("1", "true", "yes")


def _load_dotenv_into_env(root_dir: Path = WORKTREE_ROOT) -> None:
    env_path = root_dir / ".env"
    if not env_path.exists():
        return
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            k = key.strip()
            if k:
                os.environ.setdefault(k, val.strip().strip('"').strip("'"))
    except OSError as exc:
        logger.debug("Failed to read .env: %s", exc)


def _resolve_tg_creds_from_conn(conn: sqlite3.Connection) -> tuple[int, str] | None:
    api_id = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    if (not api_id or not api_hash) and conn is not None:
        try:
            rows = dict(
                conn.execute(
                    "SELECT key, value FROM kv_settings WHERE key IN ('tg_api_id', 'tg_api_hash')"
                ).fetchall()
            )
            api_id = api_id or str(rows.get("tg_api_id") or "").strip()
            api_hash = api_hash or str(rows.get("tg_api_hash") or "").strip()
        except sqlite3.Error as exc:
            logger.debug("Failed reading kv_settings tg creds: %s", exc)
    if not api_id or not api_hash:
        api_id = "2040"
        api_hash = "b18441a1ff607e10a989891a5462e627"
    try:
        return int(api_id), api_hash
    except (TypeError, ValueError):
        return None


def _msg_utc_date_str(msg: Any) -> str:
    dt = getattr(msg, "date", None)
    if dt is None:
        return ""
    try:
        if getattr(dt, "tzinfo", None) is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


def select_unread_reengage_candidates(
    conn: sqlite3.Connection,
    *,
    campaign_id: int = 27,
    prior_campaign_id: int = 5,
) -> dict[str, Any]:
    """Identify exact skipped recipients in `campaign_id` whose sole prior campaign is `prior_campaign_id` with 0 reads/replies."""
    target_rows = [
        as_dict(r)
        for r in conn.execute(
            """
            SELECT id, campaign_id, lead_id, assigned_account_id, telegram_user_id,
                   username, phone, name, company, step1_text, current_step, status,
                   error_text, extra_json, sent_account_id, last_sent_at
            FROM campaign_recipients
            WHERE campaign_id = ?
              AND COALESCE(current_step, 0) = 0
              AND COALESCE(error_text, '') LIKE 'Пропущен дубль%'
            ORDER BY id ASC
            """,
            (int(campaign_id),),
        ).fetchall()
    ]

    def _table_cols(tbl: str) -> set[str]:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}

    cr_cols = _table_cols("campaign_recipients")
    read_at_sel = "read_at" if "read_at" in cr_cols else "NULL AS read_at"

    other_rows = [
        as_dict(r)
        for r in conn.execute(
            f"""
            SELECT id, campaign_id, lead_id, sent_account_id, assigned_account_id,
                   telegram_user_id, username, phone, status, current_step,
                   last_sent_at, {read_at_sel}, extra_json
            FROM campaign_recipients
            WHERE campaign_id != ?
              AND (
                  COALESCE(current_step, 0) >= 1
                  OR status IN ('in_progress', 'completed', 'replied')
              )
            """,
            (int(campaign_id),),
        ).fetchall()
    ]

    cr_by_lead: dict[int, list[dict[str, Any]]] = defaultdict(list)
    cr_by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    cr_by_tg: dict[int, list[dict[str, Any]]] = defaultdict(list)
    cr_by_phone: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for r in other_rows:
        lid = safe_int(r.get("lead_id"))
        if lid is not None:
            cr_by_lead[lid].append(r)
        uname = _norm_username(r.get("username"))
        if uname:
            cr_by_user[uname].append(r)
        tg_id = safe_int(r.get("telegram_user_id"))
        if tg_id is not None and not _is_synthetic_peer_id(tg_id):
            cr_by_tg[tg_id].append(r)
        phone_d = _norm_phone_digits(r.get("phone"))
        if phone_d:
            cr_by_phone[phone_d].append(r)

    lead_cols = _table_cols("leads")
    dnc_sel = "COALESCE(do_not_contact, 0) AS do_not_contact" if "do_not_contact" in lead_cols else "0 AS do_not_contact"
    lead_by_id: dict[int, dict[str, Any]] = {}
    leads_by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lr_raw in conn.execute(
        f"SELECT id, username, telegram_user_id, phone, status, {dnc_sel} FROM leads"
    ).fetchall():
        lr = as_dict(lr_raw)
        lid = safe_int(lr.get("id"))
        if lid is not None:
            lead_by_id[lid] = lr
        uname = _norm_username(lr.get("username"))
        if uname:
            leads_by_user[uname].append(lr)

    dlg_cols = _table_cols("dialogs")
    lfp_sel = "COALESCE(last_from_peer, 0) AS last_from_peer" if "last_from_peer" in dlg_cols else "0 AS last_from_peer"
    ro_sel = "COALESCE(read_outbox_max_id, 0) AS read_outbox_max_id" if "read_outbox_max_id" in dlg_cols else "0 AS read_outbox_max_id"
    dlg_by_lead: dict[int, list[dict[str, Any]]] = defaultdict(list)
    dlg_by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    dlg_by_peer: dict[int, list[dict[str, Any]]] = defaultdict(list)
    dlg_by_phone: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d_raw in conn.execute(
        f"""
        SELECT id, account_id, peer_id, peer_type, username, phone, lead_id,
               {lfp_sel}, {ro_sel}
        FROM dialogs
        """
    ).fetchall():
        d = as_dict(d_raw)
        dlid = safe_int(d.get("lead_id"))
        if dlid is not None:
            dlg_by_lead[dlid].append(d)
        uname = _norm_username(d.get("username"))
        if uname:
            dlg_by_user[uname].append(d)
        pid = safe_int(d.get("peer_id"))
        if pid is not None and not _is_synthetic_peer_id(pid):
            dlg_by_peer[pid].append(d)
        pdig = _norm_phone_digits(d.get("phone"))
        if pdig:
            dlg_by_phone[pdig].append(d)

    msg_cols = _table_cols("messages")
    del_where = "WHERE deleted_at IS NULL" if "deleted_at" in msg_cols else ""
    msg_stats: dict[int, tuple[int, int]] = {}
    for row in conn.execute(
        f"""
        SELECT dialog_id,
               SUM(CASE WHEN direction = 'in' THEN 1 ELSE 0 END) AS in_cnt,
               SUM(CASE WHEN direction = 'out' THEN 1 ELSE 0 END) AS out_cnt
        FROM messages
        {del_where}
        GROUP BY dialog_id
        """
    ).fetchall():
        msg_stats[int(row["dialog_id"])] = (int(row["in_cnt"] or 0), int(row["out_cnt"] or 0))

    accounts_by_id: dict[int, dict[str, Any]] = {}
    account_id_by_uname: dict[str, int] = {}
    for a_raw in conn.execute("SELECT * FROM accounts").fetchall():
        a = as_dict(a_raw)
        aid = safe_int(a.get("id"))
        if aid is None:
            continue
        accounts_by_id[aid] = a
        au = _norm_username(a.get("telegram_username"))
        if au:
            account_id_by_uname[au] = aid

    excluded_reasons: Counter[str] = Counter()
    candidates: list[dict[str, Any]] = []

    for rec in target_rows:
        uname = _norm_username(rec.get("username"))
        lid = safe_int(rec.get("lead_id"))
        tg_id = safe_int(rec.get("telegram_user_id"))
        real_tg_id = tg_id if (tg_id is not None and not _is_synthetic_peer_id(tg_id)) else None
        phone_d = _norm_phone_digits(rec.get("phone"))

        matched_cr_map: dict[int, dict[str, Any]] = {}
        for pool in (
            cr_by_lead.get(lid, []) if lid is not None else [],
            cr_by_user.get(uname, []) if uname else [],
            cr_by_tg.get(real_tg_id, []) if real_tg_id is not None else [],
            cr_by_phone.get(phone_d, []) if phone_d else [],
        ):
            for mr in pool:
                matched_cr_map[int(mr["id"])] = mr
        matched_cr = list(matched_cr_map.values())
        if not matched_cr:
            excluded_reasons["no_prior_cr_match"] += 1
            continue

        prior_cids = {int(mr["campaign_id"]) for mr in matched_cr}
        if prior_cids != {int(prior_campaign_id)}:
            excluded_reasons["other_prior_campaign"] += 1
            continue

        # Gather all matching dialogs
        matched_dlg_map: dict[int, dict[str, Any]] = {}
        candidate_lead_ids: set[int] = set()
        if lid is not None:
            candidate_lead_ids.add(lid)
        candidate_peer_ids: set[int] = set()
        if real_tg_id is not None:
            candidate_peer_ids.add(real_tg_id)
        for mr in matched_cr:
            mlid = safe_int(mr.get("lead_id"))
            if mlid is not None:
                candidate_lead_ids.add(mlid)
            mtgid = safe_int(mr.get("telegram_user_id"))
            if mtgid is not None and not _is_synthetic_peer_id(mtgid):
                candidate_peer_ids.add(mtgid)
        if uname:
            for lr in leads_by_user.get(uname, []):
                llid = safe_int(lr.get("id"))
                if llid is not None:
                    candidate_lead_ids.add(llid)

        for clid in candidate_lead_ids:
            for d in dlg_by_lead.get(clid, []):
                matched_dlg_map[int(d["id"])] = d
        if uname:
            for d in dlg_by_user.get(uname, []):
                matched_dlg_map[int(d["id"])] = d
        for cpid in candidate_peer_ids:
            for d in dlg_by_peer.get(cpid, []):
                matched_dlg_map[int(d["id"])] = d
        if phone_d:
            for d in dlg_by_phone.get(phone_d, []):
                matched_dlg_map[int(d["id"])] = d
        matched_dlgs = list(matched_dlg_map.values())

        # Check DB reply / DNC / read signals
        lead_stopped = False
        for clid in candidate_lead_ids:
            lr = lead_by_id.get(clid)
            if lr is None:
                continue
            lstatus = str(lr.get("status") or "").strip().lower()
            if lstatus in _STOP_LEAD_STATUSES or int(lr.get("do_not_contact") or 0) == 1:
                lead_stopped = True
                break
        if lead_stopped:
            excluded_reasons["lead_status_stopped"] += 1
            continue

        has_reply = False
        has_read = False
        for mr in matched_cr:
            ex_mr = _parse_extra_json(mr.get("extra_json"))
            if str(mr.get("status") or "").strip().lower() == "replied" or (
                safe_int(ex_mr.get("in_count"), 0) or 0
            ) > 0:
                has_reply = True
            if (mr.get("read_at") is not None and str(mr.get("read_at")).strip() != "") or _is_truthy(
                ex_mr.get("last_out_read")
            ):
                has_read = True

        for d in matched_dlgs:
            in_cnt, _ = msg_stats.get(int(d["id"]), (0, 0))
            if in_cnt > 0 or int(d.get("last_from_peer") or 0) == 1:
                has_reply = True
            if int(d.get("read_outbox_max_id") or 0) > 0:
                has_read = True

        if has_reply:
            excluded_reasons["db_replied"] += 1
            continue
        if has_read:
            excluded_reasons["db_read"] += 1
            continue

        # Pick best peer_id if available across dialogs / records
        best_real_peer_id: int | None = real_tg_id
        if best_real_peer_id is None:
            for d in matched_dlgs:
                dpid = safe_int(d.get("peer_id"))
                if dpid is not None and not _is_synthetic_peer_id(dpid):
                    best_real_peer_id = dpid
                    break
        if best_real_peer_id is None and candidate_peer_ids:
            best_real_peer_id = next(iter(sorted(candidate_peer_ids)))

        # Resolve prior sending account_id
        def _is_active_ws(acc_id: int | None) -> bool:
            if acc_id is None:
                return False
            acc = accounts_by_id.get(acc_id)
            if not acc:
                return False
            return (
                str(acc.get("status") or "").strip().lower() == "connected"
                and str(acc.get("health") or "").strip().lower() == "active"
                and str(acc.get("access_scope") or "").strip().lower() == "workspace"
                and str(acc.get("provider") or "telegram").strip().lower() != "whatsapp"
                and bool(str(acc.get("session_string") or "").strip())
            )

        prior_account_id: int | None = None
        if matched_dlgs:
            # Prefer an active workspace account dialog if multiple, else one with out_cnt>0, else first dialog
            ranked_dlgs = sorted(
                matched_dlgs,
                key=lambda d: (
                    0 if _is_active_ws(safe_int(d.get("account_id"))) else 1,
                    0 if msg_stats.get(int(d["id"]), (0, 0))[1] > 0 else 1,
                    int(d["id"]),
                ),
            )
            prior_account_id = safe_int(ranked_dlgs[0].get("account_id"))
        if prior_account_id is None:
            for mr in matched_cr:
                sid = safe_int(mr.get("sent_account_id"))
                if sid is not None:
                    prior_account_id = sid
                    break
        if prior_account_id is None:
            for mr in matched_cr:
                ex_mr = _parse_extra_json(mr.get("extra_json"))
                s_handle = _norm_username(ex_mr.get("sender_account"))
                if s_handle and s_handle in account_id_by_uname:
                    prior_account_id = account_id_by_uname[s_handle]
                    break

        acc_row = accounts_by_id.get(prior_account_id) if prior_account_id is not None else None
        active_ws = _is_active_ws(prior_account_id)
        candidates.append(
            {
                "recipient_id": int(rec["id"]),
                "campaign_id": int(rec["campaign_id"]),
                "lead_id": lid,
                "username": uname,
                "real_peer_id": best_real_peer_id,
                "name": str(rec.get("name") or ""),
                "company": str(rec.get("company") or ""),
                "extra_json": rec.get("extra_json"),
                "prior_account_id": prior_account_id,
                "prior_account_username": str(acc_row.get("telegram_username") or "") if acc_row else "",
                "prior_account_health": str(acc_row.get("health") or "unknown") if acc_row else "none",
                "prior_account_status": str(acc_row.get("status") or "unknown") if acc_row else "none",
                "is_active_workspace": active_ws,
                "dialog_ids": [int(d["id"]) for d in matched_dlgs],
                "prior_recipient_ids": [int(mr["id"]) for mr in matched_cr],
            }
        )

    return {
        "total_skipped_in_campaign": len(target_rows),
        "selected_count": len(candidates),
        "excluded_reasons": dict(excluded_reasons),
        "candidates": candidates,
        "accounts_by_id": accounts_by_id,
    }


def build_hydrated_gateway(
    conn: sqlite3.Connection,
    accounts_by_id: dict[int, dict[str, Any]],
    account_ids: list[int],
) -> TelethonGateway:
    """Instantiate TelethonGateway hydrated strictly from workspace DB rows (never touching disk/personal sessions)."""
    _load_dotenv_into_env(WORKTREE_ROOT)
    gw = TelethonGateway()
    global_creds = _resolve_tg_creds_from_conn(conn)

    for aid in account_ids:
        acc = accounts_by_id.get(aid)
        if not acc:
            continue
        sess_path = str(acc.get("session_path") or f"data/sessions/{aid}.session")
        sess_str = str(acc.get("session_string") or "").strip()
        if sess_str:
            gw.set_session_string(sess_path, sess_str)
        gw._account_ids[sess_path] = int(aid)

        raw_proxy = str(acc.get("proxy_url") or "").strip()
        if raw_proxy.lower() in ("direct", "none", "off"):
            gw.set_proxy(sess_path, raw_proxy)
        elif "://" in raw_proxy:
            gw.set_proxy(sess_path, raw_proxy)
        else:
            resolved_nm = build_nodemaven_proxy_url(
                account_key=int(aid),
                phone=acc.get("phone"),
                preset=raw_proxy or "auto",
                conn=conn,
            )
            gw.set_proxy(sess_path, resolved_nm or raw_proxy or None)

        acc_api_id = safe_int(acc.get("api_id"))
        acc_api_hash = str(acc.get("api_hash") or "").strip()
        if acc_api_id and acc_api_hash:
            gw.set_app_credentials(sess_path, acc_api_id, acc_api_hash)
        elif global_creds is not None:
            gw.set_app_credentials(sess_path, global_creds[0], global_creds[1])

        defaults = deterministic_device_profile(int(aid))
        gw.set_device_profile(
            sess_path,
            device_model=acc.get("device_model") or defaults.get("device_model"),
            system_version=acc.get("system_version") or defaults.get("system_version"),
            app_version=acc.get("app_version") or defaults.get("app_version"),
            lang_code=acc.get("lang_code") or defaults.get("lang_code"),
            system_lang_code=acc.get("system_lang_code") or defaults.get("system_lang_code"),
        )
    return gw


def _soft_delete_prior_out_messages(
    conn: sqlite3.Connection,
    dialog_ids: list[int],
    *,
    now_iso: str,
    cutoff_date: str,
) -> int:
    if not dialog_ids:
        return 0
    ph = ",".join("?" for _ in dialog_ids)
    cur = conn.execute(
        f"""
        UPDATE messages
        SET deleted_at = ?,
            deleted_by = 'reengage_cleanup',
            updated_at = ?
        WHERE dialog_id IN ({ph})
          AND direction = 'out'
          AND deleted_at IS NULL
          AND (COALESCE(sent_at, '') = '' OR substr(sent_at, 1, 10) < ?)
        """,
        (now_iso, now_iso, *dialog_ids, cutoff_date),
    )
    return int(cur.rowcount or 0)


async def _resolve_user_entity_for_cleanup(
    client: Any,
    candidate: dict[str, Any],
    *,
    dialogs_warmed: set[int],
    account_id: int,
) -> tuple[Any | None, str | None]:
    from telethon.tl.types import User

    uname = candidate.get("username") or ""
    real_peer_id = candidate.get("real_peer_id")

    if uname:
        try:
            ent = await asyncio.wait_for(client.get_entity(f"@{uname}"), timeout=_RPC_TIMEOUT_SEC)
            if not isinstance(ent, User):
                return None, "non_user_peer_skip"
            return ent, None
        except Exception as exc:
            health = _classify_session_error(exc).get("health")
            if health in ("unauthorized", "banned", "frozen"):
                raise
            cls_name = type(exc).__name__
            if "FloodWait" in cls_name:
                raise
            # Only fall back to peer_id if username lookup explicitly couldn't find user
            if not real_peer_id:
                return None, f"peer_not_found_skip:{cls_name}"

    if real_peer_id is not None:
        try:
            ent = await asyncio.wait_for(client.get_entity(int(real_peer_id)), timeout=_RPC_TIMEOUT_SEC)
            if not isinstance(ent, User):
                return None, "non_user_peer_skip"
            return ent, None
        except Exception as exc:
            health = _classify_session_error(exc).get("health")
            if health in ("unauthorized", "banned", "frozen"):
                raise
            if "FloodWait" in type(exc).__name__:
                raise
            if "could not find the input entity" in str(exc).casefold() and account_id not in dialogs_warmed:
                dialogs_warmed.add(account_id)
                try:
                    await asyncio.wait_for(client.get_dialogs(limit=200), timeout=_RPC_TIMEOUT_SEC)
                    ent = await asyncio.wait_for(client.get_entity(int(real_peer_id)), timeout=_RPC_TIMEOUT_SEC)
                    if not isinstance(ent, User):
                        return None, "non_user_peer_skip"
                    return ent, None
                except Exception as inner_exc:
                    if _classify_session_error(inner_exc).get("health") in ("unauthorized", "banned", "frozen"):
                        raise
                    if "FloodWait" in type(inner_exc).__name__:
                        raise
                    return None, f"peer_not_found_skip:{type(inner_exc).__name__}"
            return None, f"peer_not_found_skip:{type(exc).__name__}"

    return None, "peer_not_found_skip:no_handle"


async def _inspect_and_delete_candidate_live(
    client: Any,
    candidate: dict[str, Any],
    *,
    apply_mode: bool,
    cutoff_date: str,
    dialogs_warmed: set[int],
    account_id: int,
) -> dict[str, Any]:
    from telethon.tl.functions.messages import GetPeerDialogsRequest
    from telethon.tl.types import InputDialogPeer

    ent, lookup_err = await _resolve_user_entity_for_cleanup(
        client,
        candidate,
        dialogs_warmed=dialogs_warmed,
        account_id=account_id,
    )
    if ent is None:
        return {"outcome": lookup_err or "peer_not_found_skip", "deleted_count": 0}

    input_peer = await client.get_input_entity(ent)
    msgs = await asyncio.wait_for(client.get_messages(ent, limit=15), timeout=_RPC_TIMEOUT_SEC)
    peer_dlgs = await asyncio.wait_for(
        client(GetPeerDialogsRequest(peers=[InputDialogPeer(peer=input_peer)])),
        timeout=_RPC_TIMEOUT_SEC,
    )
    live_ro = 0
    dlg_objs = getattr(peer_dlgs, "dialogs", None) or []
    if dlg_objs:
        live_ro = int(getattr(dlg_objs[0], "read_outbox_max_id", 0) or 0)

    # Live Guard 1: incoming human reply exists in Telegram
    for m in msgs or []:
        if not getattr(m, "out", False) and getattr(m, "action", None) is None:
            return {"outcome": "live_replied_skip", "deleted_count": 0}

    # Live Guard 2: outgoing prior message was read by recipient
    out_msgs = [
        m
        for m in (msgs or [])
        if getattr(m, "out", False)
        and getattr(m, "action", None) is None
        and _msg_utc_date_str(m) < cutoff_date
    ]
    if out_msgs:
        max_out_id = max(int(m.id) for m in out_msgs)
        if live_ro > 0 and live_ro >= max_out_id:
            return {"outcome": "live_read_skip", "deleted_count": 0}
        if apply_mode:
            await asyncio.wait_for(
                client.delete_messages(ent, [int(m.id) for m in out_msgs], revoke=True),
                timeout=_RPC_TIMEOUT_SEC,
            )
            return {"outcome": "deleted_and_unlock", "deleted_count": len(out_msgs)}
        return {"outcome": "would_delete_and_unlock", "deleted_count": len(out_msgs)}

    return {"outcome": "no_msgs_found_unlock", "deleted_count": 0}


async def run_cleanup_and_unlock(
    conn: sqlite3.Connection,
    *,
    campaign_id: int = 27,
    prior_campaign_id: int = 5,
    apply_mode: bool = False,
    db_only: bool = False,
    delete_delay: float = 0.5,
    cutoff_date: str = _DEFAULT_CUTOFF_DATE,
    inspect_delete_fn=None,
) -> dict[str, Any]:
    selection = select_unread_reengage_candidates(
        conn,
        campaign_id=campaign_id,
        prior_campaign_id=prior_campaign_id,
    )
    candidates: list[dict[str, Any]] = selection["candidates"]
    accounts_by_id: dict[int, dict[str, Any]] = selection["accounts_by_id"]

    by_account: dict[int, list[dict[str, Any]]] = defaultdict(list)
    inactive_candidates: list[dict[str, Any]] = []
    for cand in candidates:
        if cand["is_active_workspace"] and cand["prior_account_id"] is not None:
            by_account[int(cand["prior_account_id"])].append(cand)
        else:
            inactive_candidates.append(cand)

    results: list[dict[str, Any]] = []

    for cand in inactive_candidates:
        results.append(
            {
                **cand,
                "outcome": "frozen_sender_new_chat_unlock",
                "deleted_count": 0,
            }
        )

    active_account_ids = sorted(by_account.keys())
    if db_only:
        for aid in active_account_ids:
            for cand in by_account[aid]:
                results.append(
                    {
                        **cand,
                        "outcome": "db_only_unlock",
                        "deleted_count": 0,
                    }
                )
    elif active_account_ids:
        gw = build_hydrated_gateway(conn, accounts_by_id, active_account_ids) if inspect_delete_fn is None else None
        dialogs_warmed: set[int] = set()
        try:
            for aid in active_account_ids:
                acc = accounts_by_id[aid]
                sess_path = str(acc.get("session_path") or f"data/sessions/{aid}.session")
                acc_cands = by_account[aid]
                client = None
                try:
                    if inspect_delete_fn is None:
                        assert gw is not None
                        async with gw._session_lock(sess_path):
                            client, _ = await gw._ensure_connected(sess_path)
                        authorized = await asyncio.wait_for(
                            client.is_user_authorized(), timeout=_RPC_TIMEOUT_SEC
                        )
                        if not authorized:
                            for cand in acc_cands:
                                results.append(
                                    {
                                        **cand,
                                        "outcome": "account_error_abort:unauthorized",
                                        "deleted_count": 0,
                                    }
                                )
                            continue
                    aborted = False
                    for idx, cand in enumerate(acc_cands):
                        if aborted:
                            results.append(
                                {
                                    **cand,
                                    "outcome": "account_error_abort:stopped",
                                    "deleted_count": 0,
                                }
                            )
                            continue
                        if idx > 0 and delete_delay > 0:
                            await asyncio.sleep(delete_delay)
                        for attempt in range(2):
                            try:
                                if inspect_delete_fn is not None:
                                    res = await inspect_delete_fn(
                                        aid,
                                        cand,
                                        apply_mode=apply_mode,
                                        cutoff_date=cutoff_date,
                                    )
                                else:
                                    res = await _inspect_and_delete_candidate_live(
                                        client,
                                        cand,
                                        apply_mode=apply_mode,
                                        cutoff_date=cutoff_date,
                                        dialogs_warmed=dialogs_warmed,
                                        account_id=aid,
                                    )
                                results.append(
                                    {
                                        **cand,
                                        "outcome": str(res["outcome"]),
                                        "deleted_count": int(res.get("deleted_count") or 0),
                                    }
                                )
                                break
                            except Exception as exc:
                                cls_name = type(exc).__name__
                                if "FloodWait" in cls_name:
                                    wait_sec = int(getattr(exc, "seconds", 0) or 0)
                                    if attempt == 0 and 0 < wait_sec <= 30:
                                        await asyncio.sleep(wait_sec + 1)
                                        continue
                                    results.append(
                                        {
                                            **cand,
                                            "outcome": f"flood_wait_skip:{wait_sec}s",
                                            "deleted_count": 0,
                                        }
                                    )
                                    aborted = True
                                    break
                                health = _classify_session_error(exc).get("health")
                                if health in ("unauthorized", "banned", "frozen"):
                                    results.append(
                                        {
                                            **cand,
                                            "outcome": f"account_error_abort:{health}",
                                            "deleted_count": 0,
                                        }
                                    )
                                    aborted = True
                                    break
                                results.append(
                                    {
                                        **cand,
                                        "outcome": f"rpc_error_skip:{cls_name}",
                                        "deleted_count": 0,
                                    }
                                )
                                break
                except Exception as acc_exc:
                    health = _classify_session_error(acc_exc).get("health") or type(acc_exc).__name__
                    for cand in acc_cands:
                        if not any(r["recipient_id"] == cand["recipient_id"] for r in results):
                            results.append(
                                {
                                    **cand,
                                    "outcome": f"account_error_abort:{health}",
                                    "deleted_count": 0,
                                }
                            )
        finally:
            if gw is not None:
                await gw.close_all()

    now_iso = utc_now()
    db_soft_deleted_msgs = 0
    unlocked_count = 0
    if apply_mode:
        for res in results:
            outcome = str(res["outcome"])
            if outcome.endswith("_unlock"):
                db_soft_deleted_msgs += _soft_delete_prior_out_messages(
                    conn,
                    res.get("dialog_ids") or [],
                    now_iso=now_iso,
                    cutoff_date=cutoff_date,
                )
                extra_obj = _parse_extra_json(res.get("extra_json"))
                extra_obj["allow_reengage_unread"] = True
                extra_obj["allow_reengage_from_campaign_id"] = int(prior_campaign_id)
                extra_obj["reengage_unlocked_at"] = now_iso
                extra_obj["reengage_cleanup_outcome"] = outcome
                extra_obj["reengage_deleted_msg_count"] = int(res.get("deleted_count") or 0)
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET status = 'pending',
                        error_text = NULL,
                        extra_json = ?,
                        updated_at = ?
                    WHERE id = ? AND campaign_id = ? AND COALESCE(current_step, 0) = 0
                    """,
                    (
                        json.dumps(extra_obj, ensure_ascii=False),
                        now_iso,
                        int(res["recipient_id"]),
                        int(campaign_id),
                    ),
                )
                unlocked_count += 1
            elif outcome == "live_replied_skip":
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET error_text = 'Пропущен: ответил в TG (live-проверка)',
                        updated_at = ?
                    WHERE id = ? AND campaign_id = ? AND COALESCE(current_step, 0) = 0
                    """,
                    (now_iso, int(res["recipient_id"]), int(campaign_id)),
                )
            elif outcome == "live_read_skip":
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET error_text = 'Пропущен: прочитал в TG (live-проверка)',
                        updated_at = ?
                    WHERE id = ? AND campaign_id = ? AND COALESCE(current_step, 0) = 0
                    """,
                    (now_iso, int(res["recipient_id"]), int(campaign_id)),
                )
        conn.commit()

    outcome_counts = Counter(str(r["outcome"]) for r in results)
    tg_deleted_total = sum(int(r.get("deleted_count") or 0) for r in results)
    return {
        "campaign_id": int(campaign_id),
        "prior_campaign_id": int(prior_campaign_id),
        "apply_mode": bool(apply_mode),
        "db_only": bool(db_only),
        "total_skipped_in_campaign": selection["total_skipped_in_campaign"],
        "selected_count": selection["selected_count"],
        "excluded_reasons": selection["excluded_reasons"],
        "active_accounts_touched": active_account_ids if not db_only else [],
        "active_account_candidates": sum(len(by_account[a]) for a in active_account_ids),
        "frozen_or_nodialog_candidates": len(inactive_candidates),
        "outcome_counts": dict(outcome_counts),
        "tg_messages_deleted_total": tg_deleted_total,
        "db_messages_soft_deleted": db_soft_deleted_msgs,
        "unlocked_count": unlocked_count,
        "details": [
            {
                "recipient_id": r["recipient_id"],
                "username": r["username"],
                "company": r["company"],
                "prior_account_id": r["prior_account_id"],
                "is_active_workspace": r["is_active_workspace"],
                "outcome": r["outcome"],
                "deleted_count": r["deleted_count"],
            }
            for r in results
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DEFAULT_DB), help="Path to CRM SQLite DB")
    parser.add_argument("--campaign-id", type=int, default=27)
    parser.add_argument("--prior-campaign-id", type=int, default=5)
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", help="Inspect only; no deletes or DB writes")
    mode_grp.add_argument("--apply", action="store_true", help="Delete unread TG messages and unlock in DB")
    parser.add_argument("--db-only", action="store_true", help="Skip live Telethon phase")
    parser.add_argument("--delete-delay", type=float, default=0.5)
    parser.add_argument("--cutoff-date", default=_DEFAULT_CUTOFF_DATE)
    parser.add_argument("--json-out", default="", help="Optional path to dump full JSON report")
    args = parser.parse_args(argv)

    apply_mode = bool(args.apply)
    conn = connect(Path(args.db))
    try:
        report = asyncio.run(
            run_cleanup_and_unlock(
                conn,
                campaign_id=int(args.campaign_id),
                prior_campaign_id=int(args.prior_campaign_id),
                apply_mode=apply_mode,
                db_only=bool(args.db_only),
                delete_delay=float(args.delete_delay),
                cutoff_date=str(args.cutoff_date),
            )
        )
    finally:
        conn.close()

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {k: v for k, v in report.items() if k != "details"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
