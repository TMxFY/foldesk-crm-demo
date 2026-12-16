#!/usr/bin/env python3
"""Sync verified B2C Telegram groups/channels into leadgen_config and perform safe CRM cleanup.

Defaults to --dry-run (strictly read-only). Pass --apply to persist changes.
Never removes database rows; only updates group lists in kv_settings.leadgen_config,
marks explicitly specified B2B talking leads as 'lost' with an audit note, and
enrolls explicitly specified untouched B2C leads/recipients.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import DEFAULT_DB, as_dict, connect, get_table_columns, utc_now  # noqa: E402
from app.leadgen_settings import (  # noqa: E402
    DEFAULT_LEADGEN_CONFIG,
    get_leadgen_config,
    save_leadgen_config,
)
from app.leads import create_lead, update_lead  # noqa: E402
from app.outreach import enroll_leads_from_crm  # noqa: E402
from leadgen.language_router import CAMPAIGN_WHALES_EN_TG  # noqa: E402
from leadgen.outreach_copy import normalize_tg_handle, sanitize_copy_text  # noqa: E402

GROUP_KEYS: tuple[str, ...] = (
    "tg_groups_old",
    "tg_groups_new",
    "tg_comment_channels",
    "gcc_tg_groups",
)

# Verified by @b2b-auditor in prod DB campaigns #26/#27/#22 and #5/#3
AUDITOR_B2B_ACTIVE_TALKING_IDS: tuple[int, ...] = (
    2306,
    2515,
    2517,
    2421,
    2480,
    2513,
    2529,
    1440,
)
AUDITOR_B2B_LEGACY_TALKING_IDS: tuple[int, ...] = (
    895,
    941,
    948,
    1038,
    1043,
    1062,
    1065,
    1068,
    1076,
    1129,
    1064,
    1073,
    1124,
    1128,
    1130,
    1131,
    1132,
    1134,
)
AUDITOR_RECOVERABLE_CAMPAIGN5_CR_IDS: tuple[int, ...] = (
    1710,
    1813,
    2054,
    2061,
    2062,
    2070,
    2081,
    2164,
)

_PERMANENT_FAILURE_MARKERS: tuple[str, ...] = (
    "no user has",
    "was deleted",
    "you can't write",
    "private",
    "hygiene",
    "allow_payment_required",
)


def _dedupe_ints(values: Sequence[int]) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for raw in values:
        val = int(raw)
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _parse_id_args(raw_items: Sequence[str]) -> list[int]:
    parsed: list[int] = []
    for item in raw_items:
        for part in str(item).split(","):
            token = part.strip()
            if not token:
                continue
            parsed.append(int(token))
    return _dedupe_ints(parsed)


def _has_outgoing_dialog_history(
    conn: sqlite3.Connection,
    *,
    lead_id: int | None,
    telegram_user_id: int | None,
    username: str | None,
) -> bool:
    clauses: list[str] = []
    params: list[Any] = []
    if lead_id is not None:
        clauses.append("d.lead_id = ?")
        params.append(int(lead_id))
    if telegram_user_id is not None:
        clauses.append("d.peer_id = ?")
        params.append(int(telegram_user_id))
    clean_user = normalize_tg_handle(username)
    if clean_user:
        clauses.append("LOWER(LTRIM(COALESCE(d.username, ''), '@')) = ?")
        params.append(clean_user.lower())
    if not clauses:
        return False
    row = conn.execute(
        f"""
        SELECT 1
        FROM dialogs d
        JOIN messages m ON m.dialog_id = d.id
        WHERE ({' OR '.join(clauses)})
          AND m.direction = 'out'
        LIMIT 1
        """,
        params,
    ).fetchone()
    return row is not None


def _is_already_in_campaign_or_contacted(
    conn: sqlite3.Connection,
    *,
    target_campaign_id: int,
    lead_id: int | None,
    telegram_user_id: int | None,
    username: str | None,
) -> str | None:
    clauses: list[str] = []
    params: list[Any] = []
    if lead_id is not None:
        clauses.append("lead_id = ?")
        params.append(int(lead_id))
    if telegram_user_id is not None:
        clauses.append("telegram_user_id = ?")
        params.append(int(telegram_user_id))
    clean_user = normalize_tg_handle(username)
    if clean_user:
        clauses.append("LOWER(LTRIM(COALESCE(username, ''), '@')) = ?")
        params.append(clean_user.lower())
    if not clauses:
        return "missing_tg_identity"
    rows = conn.execute(
        f"""
        SELECT campaign_id, status, current_step, last_sent_at
        FROM campaign_recipients
        WHERE {' OR '.join(clauses)}
        """,
        params,
    ).fetchall()
    for row in rows:
        r = as_dict(row)
        if int(r["campaign_id"]) == int(target_campaign_id):
            return "already_in_target_campaign"
        if int(r.get("current_step") or 0) > 0 or r.get("last_sent_at"):
            return f"already_contacted_in_campaign_{r['campaign_id']}"
        if str(r.get("status") or "") in ("pending", "in_progress", "completed", "replied"):
            return f"active_or_done_in_campaign_{r['campaign_id']}"
    if _has_outgoing_dialog_history(
        conn,
        lead_id=lead_id,
        telegram_user_id=telegram_user_id,
        username=clean_user,
    ):
        return "has_outgoing_dialog_messages"
    return None


def _compute_groups_plan(conn: sqlite3.Connection) -> tuple[dict[str, list[str]], dict[str, Any]]:
    current_cfg = get_leadgen_config(conn)
    cur_b2b = current_cfg.get("b2b") or {}
    desired: dict[str, list[str]] = {}
    diff: dict[str, Any] = {}
    for key in GROUP_KEYS:
        cur_list = [str(x) for x in (cur_b2b.get(key) or [])]
        new_list = [str(x) for x in (DEFAULT_LEADGEN_CONFIG["b2b"].get(key) or [])]
        cur_low = {x.lower(): x for x in cur_list}
        new_low = {x.lower(): x for x in new_list}
        desired[key] = new_list
        diff[key] = {
            "before_count": len(cur_list),
            "after_count": len(new_list),
            "added": [x for x in new_list if x.lower() not in cur_low],
            "removed": [x for x in cur_list if x.lower() not in new_low],
        }
    return desired, diff


def _plan_and_apply_mark_lost(
    conn: sqlite3.Connection,
    lead_ids: Sequence[int],
    *,
    lost_note: str,
    apply: bool,
) -> dict[str, Any]:
    clean_note = sanitize_copy_text(lost_note).strip() or "B2B/non-ICP audit disqualifier"
    updated: list[dict[str, Any]] = []
    skipped_already_lost: list[int] = []
    skipped_not_talking: list[dict[str, Any]] = []
    missing: list[int] = []

    for lid in _dedupe_ints(lead_ids):
        row = conn.execute(
            "SELECT id, status, username, company, note FROM leads WHERE id = ?",
            (lid,),
        ).fetchone()
        if row is None:
            missing.append(lid)
            continue
        lead = as_dict(row)
        status = str(lead.get("status") or "").strip().lower()
        if status == "lost":
            skipped_already_lost.append(lid)
            continue
        if status != "talking":
            skipped_not_talking.append({"id": lid, "status": status})
            continue

        existing_note = sanitize_copy_text(str(lead.get("note") or "")).strip()
        if clean_note in existing_note:
            new_note = existing_note
        elif existing_note:
            new_note = f"{existing_note}\n[{clean_note}]"
        else:
            new_note = f"[{clean_note}]"

        if apply:
            update_lead(conn, lid, status="lost", note=new_note)
        updated.append(
            {
                "id": lid,
                "username": lead.get("username"),
                "company": lead.get("company"),
                "from_status": status,
                "to_status": "lost",
            }
        )

    return {
        "requested": len(_dedupe_ints(lead_ids)),
        "updated": updated,
        "skipped_already_lost": skipped_already_lost,
        "skipped_not_talking": skipped_not_talking,
        "missing": missing,
    }


def _resolve_or_create_lead_for_cr(
    conn: sqlite3.Connection,
    cr: dict[str, Any],
) -> int:
    if cr.get("lead_id") is not None:
        return int(cr["lead_id"])
    tg_uid = cr.get("telegram_user_id")
    username = normalize_tg_handle(cr.get("username"))
    if tg_uid is not None:
        existing = conn.execute(
            "SELECT id FROM leads WHERE telegram_user_id = ? LIMIT 1",
            (int(tg_uid),),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])
    if username:
        existing = conn.execute(
            "SELECT id FROM leads WHERE LOWER(LTRIM(COALESCE(username, ''), '@')) = ? AND COALESCE(provider, 'telegram') = 'telegram' LIMIT 1",
            (username.lower(),),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])

    company = sanitize_copy_text(str(cr.get("company") or "")).strip() or None
    note = sanitize_copy_text(str(cr.get("note") or "")).strip() or None
    category = sanitize_copy_text(str(cr.get("category") or "")).strip() or None
    created = create_lead(
        conn,
        telegram_user_id=int(tg_uid) if tg_uid is not None else None,
        username=username or None,
        name=(cr.get("name") or username or company or f"Lead {cr['id']}"),
        status="new",
        provider="telegram",
        company=company,
        niche=category,
        url=str(cr.get("website") or "").strip() or None,
        note=note,
        lead_source="campaign5_recovery",
    )
    return int(created["id"])


def _plan_and_apply_enrollments(
    conn: sqlite3.Connection,
    *,
    enroll_lead_ids: Sequence[int],
    enroll_cr_ids: Sequence[int],
    target_campaign: str | None,
    apply: bool,
) -> dict[str, Any]:
    if not enroll_lead_ids and not enroll_cr_ids:
        return {"target_campaign": None, "leads": [], "crs": [], "skipped": []}

    cfg = get_leadgen_config(conn)
    camp_name = str(
        target_campaign
        or (cfg.get("b2b") or {}).get("target_campaign_tg")
        or CAMPAIGN_WHALES_EN_TG
    ).strip()
    camp_row = conn.execute(
        "SELECT id, name, status FROM campaigns WHERE name = ? ORDER BY id LIMIT 1",
        (camp_name,),
    ).fetchone()
    if camp_row is None:
        raise LookupError(f"Target campaign not found: {camp_name}")
    target_camp_id = int(camp_row["id"])

    lead_cols = get_table_columns(conn, "leads")
    has_dnc = "do_not_contact" in lead_cols

    eligible_leads: list[int] = []
    planned_leads: list[dict[str, Any]] = []
    planned_crs: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for lid in _dedupe_ints(enroll_lead_ids):
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (lid,)).fetchone()
        if row is None:
            skipped.append({"kind": "lead", "id": lid, "reason": "not_found"})
            continue
        lead = as_dict(row)
        if str(lead.get("provider") or "telegram").strip().lower() != "telegram":
            skipped.append({"kind": "lead", "id": lid, "reason": "non_telegram_provider"})
            continue
        if str(lead.get("status") or "").strip().lower() in ("lost", "won"):
            skipped.append({"kind": "lead", "id": lid, "reason": f"status_{lead.get('status')}"})
            continue
        if has_dnc and int(lead.get("do_not_contact") or 0) == 1:
            skipped.append({"kind": "lead", "id": lid, "reason": "do_not_contact"})
            continue
        username = normalize_tg_handle(lead.get("username"))
        tg_uid = lead.get("telegram_user_id")
        if not username and tg_uid is None:
            skipped.append({"kind": "lead", "id": lid, "reason": "no_tg_handle_or_id"})
            continue
        conflict = _is_already_in_campaign_or_contacted(
            conn,
            target_campaign_id=target_camp_id,
            lead_id=lid,
            telegram_user_id=int(tg_uid) if tg_uid is not None else None,
            username=username,
        )
        if conflict:
            skipped.append({"kind": "lead", "id": lid, "reason": conflict})
            continue
        eligible_leads.append(lid)
        planned_leads.append({"id": lid, "username": username, "company": lead.get("company")})

    eligible_crs: list[dict[str, Any]] = []
    for cr_id in _dedupe_ints(enroll_cr_ids):
        row = conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (cr_id,)).fetchone()
        if row is None:
            skipped.append({"kind": "cr", "id": cr_id, "reason": "not_found"})
            continue
        cr = as_dict(row)
        if int(cr.get("current_step") or 0) != 0 or cr.get("last_sent_at"):
            skipped.append({"kind": "cr", "id": cr_id, "reason": "already_sent_step"})
            continue
        err_low = str(cr.get("error_text") or "").lower()
        if any(marker in err_low for marker in _PERMANENT_FAILURE_MARKERS):
            skipped.append({"kind": "cr", "id": cr_id, "reason": "permanent_tg_error"})
            continue
        username = normalize_tg_handle(cr.get("username"))
        tg_uid = cr.get("telegram_user_id")
        if not username and tg_uid is None:
            skipped.append({"kind": "cr", "id": cr_id, "reason": "no_tg_handle_or_id"})
            continue
        conflict = _is_already_in_campaign_or_contacted(
            conn,
            target_campaign_id=target_camp_id,
            lead_id=int(cr["lead_id"]) if cr.get("lead_id") is not None else None,
            telegram_user_id=int(tg_uid) if tg_uid is not None else None,
            username=username,
        )
        if conflict:
            skipped.append({"kind": "cr", "id": cr_id, "reason": conflict})
            continue
        eligible_crs.append(cr)
        planned_crs.append(
            {
                "cr_id": cr_id,
                "username": username,
                "telegram_user_id": tg_uid,
                "company": cr.get("company"),
            }
        )

    enrolled_counts = {"from_leads": 0, "from_crs": 0}
    if apply:
        if eligible_leads:
            res = enroll_leads_from_crm(conn, target_camp_id, lead_ids=eligible_leads)
            enrolled_counts["from_leads"] = int(res.get("imported", 0))
        for cr in eligible_crs:
            resolved_lid = _resolve_or_create_lead_for_cr(conn, cr)
            res = enroll_leads_from_crm(conn, target_camp_id, lead_ids=[resolved_lid])
            if int(res.get("imported", 0)) > 0:
                enrolled_counts["from_crs"] += 1
                now = utc_now()
                conn.execute(
                    """
                    UPDATE campaign_recipients
                    SET company = COALESCE(company, ?),
                        website = COALESCE(website, ?),
                        category = COALESCE(category, ?),
                        their_angle = COALESCE(their_angle, ?),
                        our_angle = COALESCE(our_angle, ?),
                        hook = COALESCE(hook, ?),
                        updated_at = ?
                    WHERE campaign_id = ? AND lead_id = ?
                    """,
                    (
                        sanitize_copy_text(str(cr.get("company") or "")).strip() or None,
                        str(cr.get("website") or "").strip() or None,
                        sanitize_copy_text(str(cr.get("category") or "")).strip() or None,
                        sanitize_copy_text(str(cr.get("their_angle") or "")).strip() or None,
                        sanitize_copy_text(str(cr.get("our_angle") or "")).strip() or None,
                        sanitize_copy_text(str(cr.get("hook") or "")).strip() or None,
                        now,
                        target_camp_id,
                        resolved_lid,
                    ),
                )
                conn.commit()

    return {
        "target_campaign": {"id": target_camp_id, "name": camp_name},
        "leads": planned_leads,
        "crs": planned_crs,
        "skipped": skipped,
        "enrolled_counts": enrolled_counts,
    }


def run_b2c_cleanup_and_groups(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    sync_groups: bool = True,
    mark_lost_ids: Sequence[int] = (),
    lost_note: str = "B2B/non-ICP audit disqualifier",
    enroll_lead_ids: Sequence[int] = (),
    enroll_cr_ids: Sequence[int] = (),
    target_campaign: str | None = None,
) -> dict[str, Any]:
    """Plan (dry-run) or apply B2C group sync, verified B2B talking->lost transitions, and untouched B2C enrollment."""
    desired_groups, groups_diff = _compute_groups_plan(conn)
    groups_applied = False
    if sync_groups and apply:
        save_leadgen_config(conn, {"b2b": desired_groups})
        groups_applied = True

    mark_lost_res = _plan_and_apply_mark_lost(
        conn,
        mark_lost_ids,
        lost_note=lost_note,
        apply=apply,
    )
    enroll_res = _plan_and_apply_enrollments(
        conn,
        enroll_lead_ids=enroll_lead_ids,
        enroll_cr_ids=enroll_cr_ids,
        target_campaign=target_campaign,
        apply=apply,
    )

    return {
        "mode": "apply" if apply else "dry-run",
        "groups_sync": {
            "enabled": bool(sync_groups),
            "applied": groups_applied,
            "diff": groups_diff,
        },
        "mark_lost": mark_lost_res,
        "enroll": enroll_res,
    }


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync B2C TG groups/channels into kv_settings.leadgen_config and perform safe B2B->lost / B2C enrollment cleanup.",
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to SQLite CRM database")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Preview changes without writing (default)")
    mode.add_argument("--apply", action="store_true", help="Persist changes to database and leadgen_config")
    parser.add_argument("--skip-groups", action="store_true", help="Skip syncing DEFAULT_LEADGEN_CONFIG TG groups/channels")
    parser.add_argument(
        "--mark-lost-ids",
        action="append",
        default=[],
        help="Comma-separated lead IDs (must currently be 'talking') to mark as 'lost'",
    )
    parser.add_argument(
        "--preset-auditor-b2b-active",
        action="store_true",
        help="Include the 8 verified active B2B talking lead IDs from @b2b-auditor",
    )
    parser.add_argument(
        "--preset-auditor-b2b-legacy",
        action="store_true",
        help="Include the 18 verified legacy #5/#3 B2B talking lead IDs from @b2b-auditor",
    )
    parser.add_argument(
        "--lost-note",
        default="B2B/non-ICP audit disqualifier",
        help="Audit note attached when moving talking leads to lost",
    )
    parser.add_argument(
        "--enroll-lead-ids",
        action="append",
        default=[],
        help="Comma-separated untouched B2C leads.id to enroll into target TG campaign",
    )
    parser.add_argument(
        "--enroll-cr-ids",
        action="append",
        default=[],
        help="Comma-separated untouched B2C campaign_recipients.id (e.g. from #5 failed) to enroll",
    )
    parser.add_argument(
        "--preset-auditor-cr-b2c",
        action="store_true",
        help="Include the 8 verified untouched B2C campaign_recipients IDs from Campaign #5 audit",
    )
    parser.add_argument(
        "--target-campaign",
        default=None,
        help="Target TG campaign name (defaults to leadgen_config.b2b.target_campaign_tg)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    apply_mode = bool(args.apply)

    mark_lost_ids = _parse_id_args(args.mark_lost_ids)
    if args.preset_auditor_b2b_active:
        mark_lost_ids.extend(AUDITOR_B2B_ACTIVE_TALKING_IDS)
    if args.preset_auditor_b2b_legacy:
        mark_lost_ids.extend(AUDITOR_B2B_LEGACY_TALKING_IDS)
    mark_lost_ids = _dedupe_ints(mark_lost_ids)

    enroll_lead_ids = _parse_id_args(args.enroll_lead_ids)
    enroll_cr_ids = _parse_id_args(args.enroll_cr_ids)
    if args.preset_auditor_cr_b2c:
        enroll_cr_ids.extend(AUDITOR_RECOVERABLE_CAMPAIGN5_CR_IDS)
    enroll_cr_ids = _dedupe_ints(enroll_cr_ids)

    conn = connect(args.db) if apply_mode else _open_readonly_sqlite(args.db)
    try:
        summary = run_b2c_cleanup_and_groups(
            conn,
            apply=apply_mode,
            sync_groups=not bool(args.skip_groups),
            mark_lost_ids=mark_lost_ids,
            lost_note=args.lost_note,
            enroll_lead_ids=enroll_lead_ids,
            enroll_cr_ids=enroll_cr_ids,
            target_campaign=args.target_campaign,
        )
    finally:
        conn.close()

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
