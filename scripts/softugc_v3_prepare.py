#!/usr/bin/env python3
"""Unified SoftUGC v3 preparation, 4-layer dossier enrichment, DB consolidation & PDF report.

Modes:
  1. --canary N --db <crm.db>: Strictly READ-ONLY on crm.db. Picks N pending step0 leads
     across EN/RU campaigns, enriches 4-layer dossiers (budget-capped), generates &
     validates SoftUGC v3 Step 1/2/3 copy, and saves JSON/HTML/PDF review artifacts.
  2. --apply-db <crm.db>: Takes timestamped SQLite backup first, enriches all unique
     pending step0 leads across EN (#27 + #22) and RU (#26 + #28), migrates & deduplicates
     recipients into single EN (#27) and RU (#26) paused campaigns, pauses legacy #22/#28/#3/#4,
     updates campaign_steps to (0h, +72h, +96h), saves dossier JSON + [SoftUGC v3 Dossier]
     CRM notes (source='manual'), restricts leadgen_config to meta_ads + tg_identity_bridge,
     and enforces outreach_autopilot_enabled='0'.
  3. --from-json <dump.json> --pdf-out <out.pdf>: Renders A4 editorial PDF locally from JSON dump.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import html as html_mod
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import DEFAULT_DB, as_dict, connect, locked_conn, safe_int, utc_now
from leadgen.lead_dossier import (
    DEFAULT_DOSSIER_CACHE_PATH,
    enrich_leads_with_dossiers,
    format_dossier_crm_note,
)
from leadgen.softugc_v3_copy import (
    POST_REPLY_PLAYBOOK,
    SOFTUGC_V3_STEP_DELAYS,
    generate_v3_sequence_for_lead,
    validate_ru_formal_vy,
    validate_v3_step1,
)

logger = logging.getLogger("scripts.softugc_v3_prepare")

TARGET_EN_CAMPAIGN_NAME = "SoftUGC — Реанимация EN (TG)"
TARGET_RU_CAMPAIGN_NAME = "Whales RU — TG"
LEGACY_PAUSE_CAMPAIGN_NAMES = (
    "Whales EN — TG",
    "SoftUGC — Реанимация RU (TG)",
    "TG Вакансии",
    "Leadgen Auto (TG)",
)
LEGACY_PAUSE_CAMPAIGN_IDS = (3, 4, 22, 28)

_LEGACY_COPY_REJECT_RE = re.compile(
    r"(?:183\.5M|doing\s+me\s+dirty|500K-2M\s+reach|ферм[уаы]|Creator\s*OS)",
    re.IGNORECASE,
)


def _load_dotenv_if_needed(env_path: Path | None = None) -> None:
    target = env_path or (ROOT / ".env")
    if not target.is_file():
        return
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def _extract_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _norm_username(raw: Any) -> str:
    return str(raw or "").strip().lstrip("@").lower()


def _detect_lead_lang(rec: Mapping[str, Any], camp_lang: str) -> str:
    if camp_lang in ("en", "ru"):
        return camp_lang
    raw_l = str(rec.get("language") or "").strip().lower()
    if raw_l in ("en", "ru"):
        return raw_l
    return "en"


def _resolve_campaign_ids(conn: sqlite3.Connection) -> dict[str, int | None]:
    rows = [
        as_dict(r)
        for r in conn.execute("SELECT id, name, status, language FROM campaigns ORDER BY id ASC").fetchall()
    ]
    by_id = {int(r["id"]): r for r in rows}
    by_name = {str(r["name"] or "").strip().lower(): r for r in rows}

    def _pick(pref_id: int, pref_name: str) -> int | None:
        if pref_name.lower() in by_name:
            return int(by_name[pref_name.lower()]["id"])
        if pref_id in by_id:
            return pref_id
        return None

    en_target = _pick(27, TARGET_EN_CAMPAIGN_NAME)
    ru_target = _pick(26, TARGET_RU_CAMPAIGN_NAME)
    en_source = _pick(22, "Whales EN — TG")
    ru_source = _pick(28, "SoftUGC — Реанимация RU (TG)")

    if en_target is None and en_source is not None:
        en_target, en_source = en_source, None
    if ru_target is None and ru_source is not None:
        ru_target, ru_source = ru_source, None

    pause_ids: list[int] = []
    for pid in LEGACY_PAUSE_CAMPAIGN_IDS:
        if pid in by_id and pid not in (en_target, ru_target) and pid not in pause_ids:
            pause_ids.append(pid)
    for pname in LEGACY_PAUSE_CAMPAIGN_NAMES:
        row = by_name.get(pname.lower())
        if row is not None:
            cid = int(row["id"])
            if cid not in (en_target, ru_target) and cid not in pause_ids:
                pause_ids.append(cid)

    return {
        "en_target": en_target,
        "ru_target": ru_target,
        "en_source": en_source if en_source != en_target else None,
        "ru_source": ru_source if ru_source != ru_target else None,
        "pause_ids": pause_ids,  # type: ignore[dict-item]
    }


def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _load_pending_step0_rows(
    conn: sqlite3.Connection,
    campaign_ids: Sequence[int],
) -> list[dict[str, Any]]:
    if not campaign_ids:
        return []
    lead_cols = _table_cols(conn, "leads")
    dnc_expr = "l.do_not_contact AS lead_do_not_contact" if "do_not_contact" in lead_cols else "0 AS lead_do_not_contact"
    dom_expr = "l.company_domain AS lead_company_domain" if "company_domain" in lead_cols else "'' AS lead_company_domain"
    ph = ",".join("?" for _ in campaign_ids)
    rows = conn.execute(
        f"""
        SELECT cr.*,
               c.name AS campaign_name,
               c.language AS campaign_language,
               c.copy_profile AS campaign_copy_profile,
               l.url AS lead_url,
               l.company AS lead_company,
               {dom_expr},
               l.niche AS lead_niche,
               l.lead_source AS lead_source,
               l.description AS lead_description,
               l.note AS lead_note,
               l.status AS lead_status,
               {dnc_expr},
               l.provider AS lead_provider
        FROM campaign_recipients cr
        JOIN campaigns c ON c.id = cr.campaign_id
        LEFT JOIN leads l ON l.id = cr.lead_id
        WHERE cr.campaign_id IN ({ph})
          AND cr.status = 'pending'
          AND COALESCE(cr.current_step, 0) = 0
        ORDER BY cr.campaign_id ASC, cr.id ASC
        """,
        tuple(int(x) for x in campaign_ids),
    ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        d = as_dict(r)
        if str(d.get("lead_status") or "").strip().lower() == "disqualified":
            continue
        if int(d.get("lead_do_not_contact") or 0) == 1:
            continue
        if str(d.get("error_text") or "").strip().lower() == "excluded_by_user":
            continue
        extra = _extract_json(d.get("extra_json"))
        lang = _detect_lead_lang(
            {"language": extra.get("language") or d.get("campaign_language")},
            str(d.get("campaign_language") or "").strip().lower(),
        )
        d["_resolved_lang"] = lang
        d["_extra_dict"] = extra
        d["website"] = (
            str(d.get("website") or "").strip()
            or str(d.get("lead_url") or "").strip()
            or str(d.get("lead_company_domain") or "").strip()
            or str(extra.get("website") or extra.get("verified_site") or extra.get("domain") or "").strip()
        )
        d["company"] = str(d.get("company") or d.get("lead_company") or "").strip()
        d["bio"] = str(extra.get("live_tg_bio") or extra.get("bio") or "").strip()
        d["live_tg_name"] = str(extra.get("live_tg_name") or d.get("name") or "").strip()
        d["live_site_title"] = str(extra.get("live_site_title") or "").strip()
        d["live_site_description"] = str(extra.get("live_site_description") or "").strip()
        d["live_site_status"] = extra.get("live_site_status")
        d["dead_website"] = str(extra.get("dead_website") or "").strip()
        d["buyer_type"] = str(extra.get("buyer_type") or "buyer").strip().lower() or "buyer"
        d["personal_channel"] = str(extra.get("personal_channel") or "").strip()
        d["group"] = str(extra.get("group") or extra.get("group_username") or "").strip()
        d["product_desc"] = str(extra.get("product_desc") or extra.get("what_they_do") or "").strip()
        if not d.get("their_angle") and d.get("lead_description"):
            d["their_angle"] = str(d.get("lead_description") or "")[:200]
        out.append(d)
    return out


def _select_canary_sample(
    conn: sqlite3.Connection,
    *,
    limit: int = 15,
) -> list[dict[str, Any]]:
    ids_map = _resolve_campaign_ids(conn)
    cand_cids = [
        x
        for x in (
            ids_map.get("en_target"),
            ids_map.get("ru_source"),
            ids_map.get("ru_target"),
            ids_map.get("en_source"),
        )
        if isinstance(x, int)
    ]
    rows = _load_pending_step0_rows(conn, cand_cids)

    def _has_real_site(row: Mapping[str, Any]) -> bool:
        w = str(row.get("website") or "").strip().lower()
        return bool(w) and not w.startswith(("https://t.me/", "http://t.me/", "t.me/"))

    def _has_meta_hint(row: Mapping[str, Any]) -> bool:
        return "meta" in str(row.get("lead_source") or "").lower()

    en_target_id = ids_map.get("en_target")
    ru_source_id = ids_map.get("ru_source")
    ru_target_id = ids_map.get("ru_target")
    en_source_id = ids_map.get("en_source")

    buckets: list[tuple[list[dict[str, Any]], int]] = [
        ([r for r in rows if r["campaign_id"] == en_target_id], 5),
        ([r for r in rows if r["campaign_id"] == ru_source_id], 5),
        ([r for r in rows if r["campaign_id"] == ru_target_id], 5),
    ]
    if en_source_id is not None:
        buckets[0][0].extend(r for r in rows if r["campaign_id"] == en_source_id)

    picked: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add_from(pool: list[dict[str, Any]], quota: int) -> None:
        sorted_pool = sorted(
            pool,
            key=lambda x: (
                0 if _has_meta_hint(x) else 1,
                0 if _has_real_site(x) else 1,
                int(x["id"]),
            ),
        )
        added = 0
        for row in sorted_pool:
            if len(picked) >= limit or added >= quota:
                break
            u_key = _norm_username(row.get("username")) or f"id:{row['id']}"
            key = (row["_resolved_lang"], u_key)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            picked.append(row)
            added += 1

    for pool, q in buckets:
        _add_from(pool, q)
    if len(picked) < limit:
        _add_from(rows, limit - len(picked))
    return picked[:limit]


def _enrich_and_generate_copy(
    leads: list[dict[str, Any]],
    *,
    cache_path: Path,
    max_treg_usd: float,
    allow_treg: bool,
    use_llm: bool,
    max_workers: int = 6,
    llm_fn: Callable[..., Any] | None = None,
    http_fetch_fn: Callable[[str], Any] | None = None,
    treg_search_fn: Callable[..., Any] | None = None,
    store_resolver_fn: Callable[[str], dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    enriched, dossier_stats = enrich_leads_with_dossiers(
        leads,
        cache_path=cache_path,
        max_workers=max(1, min(8, int(max_workers))),
        max_treg_usd=max_treg_usd,
        allow_treg=allow_treg,
        allow_social_freshness=False,
        http_fetch_fn=http_fetch_fn,
        treg_search_fn=treg_search_fn,
        store_resolver_fn=store_resolver_fn,
    )

    generated: list[dict[str, Any] | None] = [None] * len(enriched)

    def _run_one(item: dict[str, Any]) -> dict[str, Any]:
        lang = "ru" if item.get("_resolved_lang") == "ru" else "en"
        dead_host = ""
        if item.get("dead_website"):
            try:
                from leadgen.treg_enrich import domain_of

                dead_host = domain_of(str(item["dead_website"]))
            except Exception:
                dead_host = ""
        forbidden_domains = (dead_host,) if dead_host else ()
        seq = generate_v3_sequence_for_lead(
            item,
            lang=lang,  # type: ignore[arg-type]
            llm_fn=llm_fn,
            use_llm=use_llm,
            forbidden_domains=forbidden_domains,
        )
        ok_s1, reason_s1 = validate_v3_step1(
            seq["step1_text"],
            lang=lang,  # type: ignore[arg-type]
            forbidden_domains=forbidden_domains,
        )
        if not ok_s1:
            raise ValueError(f"v3 Step 1 validation failed for id={item.get('id')}: {reason_s1}")
        if lang == "ru":
            for lbl, txt in (
                ("step2", seq["step2_text"]),
                ("step3", seq["step3_text"]),
            ):
                ok_vy, reason_vy = validate_ru_formal_vy(txt)
                if not ok_vy:
                    raise ValueError(f"v3 {lbl} RU formal-vy failed: {reason_vy}")
        merged = dict(item)
        merged["v3_copy"] = seq
        return merged

    if enriched:
        workers = max(1, min(int(max_workers), len(enriched)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fmap = {pool.submit(_run_one, item): idx for idx, item in enumerate(enriched)}
            for fut in as_completed(fmap):
                idx = fmap[fut]
                generated[idx] = fut.result()

    out_items = [x for x in generated if x is not None]
    llm_ok = sum(1 for x in out_items if (x.get("v3_copy") or {}).get("personalization_source") == "llm")
    fb_cnt = sum(
        1 for x in out_items if (x.get("v3_copy") or {}).get("personalization_source") != "llm"
    )
    copy_stats = {
        "total": len(out_items),
        "llm_count": llm_ok,
        "fallback_count": fb_cnt,
        "fallback_rate": round(fb_cnt / len(out_items), 4) if out_items else 0.0,
    }
    return out_items, {"dossier": dossier_stats, "copy": copy_stats}


def _backup_sqlite(db_path: Path) -> Path:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak_dir = db_path.parent / "leadgen_state"
    bak_dir.mkdir(parents=True, exist_ok=True)
    bak_path = bak_dir / f"{db_path.name}.bak.{ts}"
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(bak_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return bak_path


def _upsert_dossier_note(
    conn: sqlite3.Connection,
    *,
    lead_id: int | None,
    note_body: str,
    now_ts: str,
) -> bool:
    if lead_id is None or int(lead_id) <= 0 or not note_body.strip():
        return False
    lead_exists = conn.execute("SELECT 1 FROM leads WHERE id = ?", (int(lead_id),)).fetchone()
    if lead_exists is None:
        return False
    existing = conn.execute(
        "SELECT id FROM notes WHERE lead_id = ? AND body LIKE '[SoftUGC v3 Dossier]%' ORDER BY id DESC LIMIT 1",
        (int(lead_id),),
    ).fetchone()
    if existing is not None:
        conn.execute(
            "UPDATE notes SET body = ?, updated_at = ? WHERE id = ?",
            (note_body, now_ts, int(existing["id"])),
        )
    else:
        conn.execute(
            """
            INSERT INTO notes (lead_id, body, source, created_at, updated_at)
            VALUES (?, ?, 'manual', ?, ?)
            """,
            (int(lead_id), note_body, now_ts, now_ts),
        )
    return True


def _load_existing_campaign_identity_sets(
    conn: sqlite3.Connection, campaign_id: int
) -> tuple[set[int], set[str], set[int]]:
    rows = conn.execute(
        "SELECT lead_id, username, telegram_user_id FROM campaign_recipients WHERE campaign_id = ?",
        (int(campaign_id),),
    ).fetchall()
    lead_ids: set[int] = set()
    usernames: set[str] = set()
    tg_ids: set[int] = set()
    for r in rows:
        if r["lead_id"] is not None:
            lead_ids.add(int(r["lead_id"]))
        u = _norm_username(r["username"])
        if u:
            usernames.add(u)
        if r["telegram_user_id"] is not None and int(r["telegram_user_id"]) > 0:
            tg_ids.add(int(r["telegram_user_id"]))
    return lead_ids, usernames, tg_ids


def _dedupe_campaign_pending_step0(
    conn: sqlite3.Connection, campaign_id: int, *, now_ts: str
) -> int:
    rows = conn.execute(
        """
        SELECT id, lead_id, username, telegram_user_id, created_at
        FROM campaign_recipients
        WHERE campaign_id = ? AND status = 'pending' AND COALESCE(current_step, 0) = 0
        ORDER BY id ASC
        """,
        (int(campaign_id),),
    ).fetchall()
    non_pending = conn.execute(
        """
        SELECT lead_id, username, telegram_user_id
        FROM campaign_recipients
        WHERE campaign_id = ? AND NOT (status = 'pending' AND COALESCE(current_step, 0) = 0)
        """,
        (int(campaign_id),),
    ).fetchall()
    seen_l: set[int] = {int(r["lead_id"]) for r in non_pending if r["lead_id"] is not None}
    seen_u: set[str] = {_norm_username(r["username"]) for r in non_pending if _norm_username(r["username"])}
    seen_t: set[int] = {
        int(r["telegram_user_id"])
        for r in non_pending
        if r["telegram_user_id"] is not None and int(r["telegram_user_id"]) > 0
    }
    deduped = 0
    for r in rows:
        lid = safe_int(r["lead_id"])
        uname = _norm_username(r["username"])
        tuid = safe_int(r["telegram_user_id"])
        is_dup = (
            (lid is not None and lid in seen_l)
            or (uname and uname in seen_u)
            or (tuid is not None and tuid > 0 and tuid in seen_t)
        )
        if is_dup:
            conn.execute(
                """
                UPDATE campaign_recipients
                SET status = 'failed', error_text = 'excluded_by_user', updated_at = ?
                WHERE id = ?
                """,
                (now_ts, int(r["id"])),
            )
            deduped += 1
        else:
            if lid is not None:
                seen_l.add(lid)
            if uname:
                seen_u.add(uname)
            if tuid is not None and tuid > 0:
                seen_t.add(tuid)
    return deduped


def _migrate_pending_step0_recipients(
    conn: sqlite3.Connection,
    *,
    source_cid: int | None,
    target_cid: int | None,
    now_ts: str,
) -> dict[str, int]:
    if source_cid is None or target_cid is None or source_cid == target_cid:
        return {"migrated": 0, "deduped": 0}
    seen_l, seen_u, seen_t = _load_existing_campaign_identity_sets(conn, target_cid)
    lead_cols = _table_cols(conn, "leads")
    dnc_expr = "l.do_not_contact AS lead_do_not_contact" if "do_not_contact" in lead_cols else "0 AS lead_do_not_contact"
    src_rows = conn.execute(
        f"""
        SELECT cr.*, l.status AS lead_status, {dnc_expr}
        FROM campaign_recipients cr
        LEFT JOIN leads l ON l.id = cr.lead_id
        WHERE cr.campaign_id = ?
          AND cr.status = 'pending'
          AND COALESCE(cr.current_step, 0) = 0
        ORDER BY cr.id ASC
        """,
        (int(source_cid),),
    ).fetchall()
    cr_cols = _table_cols(conn, "campaign_recipients")
    opt_cols = [c for c in ("pain_angle", "quality_score", "added_date") if c in cr_cols]
    vk_col = ", variant_key" if "variant_key" in cr_cols else ""
    vk_val = ", NULL" if "variant_key" in cr_cols else ""
    opt_col_sql = "".join(f", {c}" for c in opt_cols)
    opt_ph_sql = "".join(", ?" for _ in opt_cols)

    migrated = 0
    deduped = 0
    for r in src_rows:
        rd = as_dict(r)
        if str(rd.get("lead_status") or "").strip().lower() == "disqualified":
            continue
        if int(rd.get("lead_do_not_contact") or 0) == 1:
            continue
        if str(rd.get("error_text") or "").strip().lower() == "excluded_by_user":
            continue
        has_tg = bool(_norm_username(rd.get("username")) or (safe_int(rd.get("telegram_user_id")) or 0) > 0)
        if not has_tg:
            continue
        lid = safe_int(rd.get("lead_id"))
        uname = _norm_username(rd.get("username"))
        tuid = safe_int(rd.get("telegram_user_id"))
        is_dup = (
            (lid is not None and lid in seen_l)
            or (uname and uname in seen_u)
            or (tuid is not None and tuid > 0 and tuid in seen_t)
        )
        if is_dup:
            conn.execute(
                """
                UPDATE campaign_recipients
                SET status = 'failed', error_text = 'excluded_by_user', updated_at = ?
                WHERE id = ?
                """,
                (now_ts, int(rd["id"])),
            )
            deduped += 1
            continue

        opt_vals = tuple(rd.get(c) for c in opt_cols)
        conn.execute(
            f"""
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id, sent_account_id,
                telegram_user_id, username, name, phone, company, note,
                website, category, their_angle, our_angle, hook,
                step1_text, step2_text, step3_text, extra_json,
                current_step, status, last_sent_at, error_text{vk_col}{opt_col_sql},
                created_at, updated_at
            ) VALUES (
                ?, ?, NULL, NULL,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                0, 'pending', NULL, NULL{vk_val}{opt_ph_sql},
                ?, ?
            )
            """,
            (
                int(target_cid),
                lid,
                tuid,
                rd.get("username"),
                rd.get("name"),
                rd.get("phone"),
                rd.get("company"),
                rd.get("note"),
                rd.get("website"),
                rd.get("category"),
                rd.get("their_angle"),
                rd.get("our_angle"),
                rd.get("hook"),
                rd.get("step1_text"),
                rd.get("step2_text"),
                rd.get("step3_text"),
                rd.get("extra_json"),
            )
            + opt_vals
            + (now_ts, now_ts),
        )
        conn.execute(
            """
            UPDATE campaign_recipients
            SET status = 'failed', error_text = 'excluded_by_user', updated_at = ?
            WHERE id = ?
            """,
            (now_ts, int(rd["id"])),
        )
        if lid is not None:
            seen_l.add(lid)
        if uname:
            seen_u.add(uname)
        if tuid is not None and tuid > 0:
            seen_t.add(tuid)
        migrated += 1
    return {"migrated": migrated, "deduped": deduped}


def _select_healthy_tg_account_ids(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute(
        """
        SELECT id FROM accounts
        WHERE lower(COALESCE(provider, 'telegram')) = 'telegram'
          AND lower(COALESCE(status, '')) = 'connected'
          AND lower(COALESCE(health, 'active')) = 'active'
        ORDER BY id ASC
        """
    ).fetchall()
    return [int(r["id"]) for r in rows]


def _replace_campaign_steps_v3(conn: sqlite3.Connection, campaign_id: int, *, now_ts: str) -> None:
    conn.execute("DELETE FROM campaign_steps WHERE campaign_id = ?", (int(campaign_id),))
    for step_order, delay_hours, tpl in (
        (1, SOFTUGC_V3_STEP_DELAYS[0], "{first_touch}"),
        (2, SOFTUGC_V3_STEP_DELAYS[1], "{followup_1}"),
        (3, SOFTUGC_V3_STEP_DELAYS[2], "{followup_2}"),
    ):
        conn.execute(
            """
            INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, image_url, created_at)
            VALUES (?, ?, ?, ?, NULL, ?)
            """,
            (int(campaign_id), step_order, delay_hours, tpl, now_ts),
        )


def _update_unified_leadgen_config(
    conn: sqlite3.Connection, *, target_en_name: str, now_ts: str
) -> dict[str, Any]:
    row = conn.execute("SELECT value FROM kv_settings WHERE key = 'leadgen_config'").fetchone()
    cfg: dict[str, Any] = {}
    if row and row["value"]:
        try:
            parsed = json.loads(str(row["value"]))
            if isinstance(parsed, dict):
                cfg = parsed
        except json.JSONDecodeError:
            cfg = {}

    from app.leadgen_settings import DEFAULT_LEADGEN_CONFIG

    b2b = cfg.setdefault("b2b", {})
    if not isinstance(b2b, dict):
        b2b = {}
        cfg["b2b"] = b2b
    b2b["enabled"] = True
    b2b["target_campaign_tg"] = target_en_name
    b2b["ofm_outreach_enabled"] = False
    raw_sources = b2b.get("sources") if isinstance(b2b.get("sources"), dict) else {}
    default_sources = (DEFAULT_LEADGEN_CONFIG.get("b2b") or {}).get("sources") or {}
    all_source_keys = set(default_sources.keys()) | set(raw_sources.keys())
    new_sources = {str(k): False for k in sorted(all_source_keys)}
    new_sources["meta_ads"] = True
    new_sources["tg_identity_bridge"] = True
    b2b["sources"] = new_sources

    for section in ("vacancies", "ru_experts", "follower_graph"):
        sub = cfg.get(section)
        if isinstance(sub, dict):
            sub["enabled"] = False

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('leadgen_config', ?, ?)",
        (json.dumps(cfg, ensure_ascii=False), now_ts),
    )
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_enabled', '0', ?)",
        (now_ts,),
    )
    return cfg


def _verify_prod_invariants(
    conn: sqlite3.Connection,
    *,
    en_cid: int | None,
    ru_cid: int | None,
    pause_ids: Sequence[int],
) -> None:
    ap_row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = 'outreach_autopilot_enabled'"
    ).fetchone()
    if ap_row is None or str(ap_row["value"]) != "0":
        raise AssertionError(f"outreach_autopilot_enabled must be '0', got {ap_row['value'] if ap_row else None!r}")

    for cid, expected_prof, expected_lang in (
        (en_cid, "softugc_v3", "en"),
        (ru_cid, "softugc_v3_ru", "ru"),
    ):
        if cid is None:
            continue
        c = conn.execute(
            "SELECT id, status, copy_profile, language FROM campaigns WHERE id = ?",
            (cid,),
        ).fetchone()
        assert c is not None
        assert c["status"] == "paused", f"campaign #{cid} must be paused, got {c['status']}"
        assert c["copy_profile"] == expected_prof, f"campaign #{cid} copy_profile={c['copy_profile']}"
        steps = conn.execute(
            "SELECT step_order, delay_hours, template_text FROM campaign_steps WHERE campaign_id = ? ORDER BY step_order",
            (cid,),
        ).fetchall()
        assert [(int(s["step_order"]), int(s["delay_hours"]), s["template_text"]) for s in steps] == [
            (1, 0, "{first_touch}"),
            (2, 72, "{followup_1}"),
            (3, 96, "{followup_2}"),
        ], f"campaign #{cid} invalid steps: {[dict(s) for s in steps]}"

        recs = conn.execute(
            """
            SELECT id, step1_text, step2_text, step3_text, extra_json
            FROM campaign_recipients
            WHERE campaign_id = ? AND status = 'pending' AND COALESCE(current_step, 0) = 0
            """,
            (cid,),
        ).fetchall()
        for rr in recs:
            s1 = str(rr["step1_text"] or "")
            s2 = str(rr["step2_text"] or "")
            s3 = str(rr["step3_text"] or "")
            for lbl, txt in (("step1", s1), ("step2", s2), ("step3", s3)):
                assert not _LEGACY_COPY_REJECT_RE.search(txt), f"legacy text in rec #{rr['id']} {lbl}: {txt[:80]}"
            ok1, r1 = validate_v3_step1(s1, lang=expected_lang)  # type: ignore[arg-type]
            assert ok1, f"invalid v3 step1 in rec #{rr['id']}: {r1}"
            if expected_lang == "ru":
                for lbl, txt in (("step1", s1), ("step2", s2), ("step3", s3)):
                    ok_vy, r_vy = validate_ru_formal_vy(txt)
                    assert ok_vy, f"RU vy violation in rec #{rr['id']} {lbl}: {r_vy}"
            ex = _extract_json(rr["extra_json"])
            assert isinstance(ex.get("dossier"), dict), f"missing dossier in rec #{rr['id']}"

    for pid in pause_ids:
        pr = conn.execute("SELECT status, leadgen_enabled FROM campaigns WHERE id = ?", (pid,)).fetchone()
        if pr is not None:
            assert pr["status"] == "paused", f"legacy campaign #{pid} must be paused, got {pr['status']}"
            assert int(pr["leadgen_enabled"] or 0) == 0, f"legacy campaign #{pid} leadgen_enabled must be 0"


def run_canary(
    *,
    db_path: Path,
    limit: int = 15,
    cache_path: Path = DEFAULT_DOSSIER_CACHE_PATH,
    max_treg_usd: float = 2.0,
    allow_treg: bool = True,
    use_llm: bool = True,
    max_workers: int = 6,
    llm_fn: Callable[..., Any] | None = None,
    http_fetch_fn: Callable[[str], Any] | None = None,
    treg_search_fn: Callable[..., Any] | None = None,
    store_resolver_fn: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read-only canary run on `limit` real leads."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sample = _select_canary_sample(conn, limit=limit)
    finally:
        conn.close()

    items, stats = _enrich_and_generate_copy(
        sample,
        cache_path=cache_path,
        max_treg_usd=max_treg_usd,
        allow_treg=allow_treg,
        use_llm=use_llm,
        max_workers=max_workers,
        llm_fn=llm_fn,
        http_fetch_fn=http_fetch_fn,
        treg_search_fn=treg_search_fn,
        store_resolver_fn=store_resolver_fn,
    )
    return _build_dump_payload(
        mode="canary",
        db_path=db_path,
        items=items,
        stats=stats,
        autopilot="0",
        campaigns_summary=[],
    )


def run_apply_db(
    *,
    db_path: Path,
    cache_path: Path = DEFAULT_DOSSIER_CACHE_PATH,
    max_treg_usd: float = 8.0,
    allow_treg: bool = True,
    use_llm: bool = True,
    max_workers: int = 6,
    llm_fn: Callable[..., Any] | None = None,
    http_fetch_fn: Callable[[str], Any] | None = None,
    treg_search_fn: Callable[..., Any] | None = None,
    store_resolver_fn: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Backup DB, consolidate campaigns, enrich all pending step0 leads, write v3 copy & dossiers."""
    if not db_path.is_file():
        raise FileNotFoundError(f"CRM DB not found: {db_path}")

    backup_path = _backup_sqlite(db_path)
    conn = connect(db_path)
    migration_stats: dict[str, Any] = {}
    try:
        ids_map = _resolve_campaign_ids(conn)
        en_cid = ids_map.get("en_target")
        ru_cid = ids_map.get("ru_target")
        en_src = ids_map.get("en_source")
        ru_src = ids_map.get("ru_source")
        pause_ids: list[int] = list(ids_map.get("pause_ids") or [])

        now_ts = utc_now()
        with locked_conn(conn):
            migration_stats["en_migrated"] = _migrate_pending_step0_recipients(
                conn, source_cid=en_src, target_cid=en_cid, now_ts=now_ts
            )
            migration_stats["ru_migrated"] = _migrate_pending_step0_recipients(
                conn, source_cid=ru_src, target_cid=ru_cid, now_ts=now_ts
            )
            dedup_en = _dedupe_campaign_pending_step0(conn, en_cid, now_ts=now_ts) if en_cid else 0
            dedup_ru = _dedupe_campaign_pending_step0(conn, ru_cid, now_ts=now_ts) if ru_cid else 0
            migration_stats["target_deduped"] = {"en": dedup_en, "ru": dedup_ru}
            conn.commit()

        active_cids = [x for x in (en_cid, ru_cid) if isinstance(x, int)]
        pending_leads = _load_pending_step0_rows(conn, active_cids)
        items, stats = _enrich_and_generate_copy(
            pending_leads,
            cache_path=cache_path,
            max_treg_usd=max_treg_usd,
            allow_treg=allow_treg,
            use_llm=use_llm,
            max_workers=max_workers,
            llm_fn=llm_fn,
            http_fetch_fn=http_fetch_fn,
            treg_search_fn=treg_search_fn,
            store_resolver_fn=store_resolver_fn,
        )

        healthy_acc_ids = _select_healthy_tg_account_ids(conn)
        acc_id_primary = healthy_acc_ids[0] if healthy_acc_ids else None
        acc_ids_json = json.dumps(healthy_acc_ids)
        custom_tpl_json = json.dumps({"ab_test": False, "variant_b_enabled": False})

        cr_cols = _table_cols(conn, "campaign_recipients")
        vk_set = "variant_key = NULL," if "variant_key" in cr_cols else ""
        with locked_conn(conn):
            now_ts = utc_now()
            notes_written = 0
            for item in items:
                v3 = item["v3_copy"]
                dossier = item["dossier"]
                new_extra = dict(item["_extra_dict"])
                new_extra["dossier"] = dossier
                new_extra["outreach_branch"] = v3["branch"]
                new_extra["copy_profile"] = v3["copy_profile"]
                new_extra["personalization_source"] = v3["personalization_source"]
                if v3.get("llm_model"):
                    new_extra["llm_model"] = v3["llm_model"]
                else:
                    new_extra.pop("llm_model", None)
                if v3.get("fallback_reason"):
                    new_extra["llm_fallback_reason"] = v3["fallback_reason"]
                else:
                    new_extra.pop("llm_fallback_reason", None)

                conn.execute(
                    f"""
                    UPDATE campaign_recipients
                    SET step1_text = ?,
                        step2_text = ?,
                        step3_text = ?,
                        our_angle = ?,
                        hook = ?,
                        {vk_set}
                        extra_json = ?,
                        updated_at = ?
                    WHERE id = ? AND status = 'pending' AND COALESCE(current_step, 0) = 0
                    """,
                    (
                        v3["step1_text"],
                        v3["step2_text"],
                        v3["step3_text"],
                        v3["step1_text"],
                        v3["step2_text"],
                        json.dumps(new_extra, ensure_ascii=False),
                        now_ts,
                        int(item["id"]),
                    ),
                )
                if _upsert_dossier_note(
                    conn,
                    lead_id=safe_int(item.get("lead_id")),
                    note_body=item.get("dossier_note") or format_dossier_crm_note(dossier),
                    now_ts=now_ts,
                ):
                    notes_written += 1

            en_name_eff = TARGET_EN_CAMPAIGN_NAME
            if en_cid is not None:
                en_row = conn.execute("SELECT name, account_id, account_ids_json FROM campaigns WHERE id = ?", (en_cid,)).fetchone()
                if en_row and en_row["name"]:
                    en_name_eff = str(en_row["name"])
                conn.execute(
                    """
                    UPDATE campaigns
                    SET status = 'paused',
                        leadgen_enabled = 1,
                        language = 'en',
                        segment = 'b2b',
                        copy_profile = 'softugc_v3',
                        leadgen_sources_json = '["meta_ads", "tg_identity_bridge"]',
                        custom_step_templates_json = ?,
                        account_id = COALESCE(account_id, ?),
                        account_ids_json = CASE WHEN COALESCE(account_ids_json, '[]') IN ('', '[]') THEN ? ELSE account_ids_json END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (custom_tpl_json, acc_id_primary, acc_ids_json, now_ts, en_cid),
                )
                _replace_campaign_steps_v3(conn, en_cid, now_ts=now_ts)

            if ru_cid is not None:
                conn.execute(
                    """
                    UPDATE campaigns
                    SET status = 'paused',
                        leadgen_enabled = 0,
                        language = 'ru',
                        segment = 'b2b',
                        copy_profile = 'softugc_v3_ru',
                        leadgen_sources_json = '[]',
                        custom_step_templates_json = ?,
                        account_id = COALESCE(account_id, ?),
                        account_ids_json = CASE WHEN COALESCE(account_ids_json, '[]') IN ('', '[]') THEN ? ELSE account_ids_json END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (custom_tpl_json, acc_id_primary, acc_ids_json, now_ts, ru_cid),
                )
                _replace_campaign_steps_v3(conn, ru_cid, now_ts=now_ts)

            for pid in pause_ids:
                conn.execute(
                    "UPDATE campaigns SET status = 'paused', leadgen_enabled = 0, updated_at = ? WHERE id = ?",
                    (now_ts, pid),
                )

            _update_unified_leadgen_config(conn, target_en_name=en_name_eff, now_ts=now_ts)
            conn.commit()
            _verify_prod_invariants(conn, en_cid=en_cid, ru_cid=ru_cid, pause_ids=pause_ids)

        camp_summary = [
            as_dict(r)
            for r in conn.execute(
                """
                SELECT c.id, c.name, c.status, c.language, c.copy_profile, c.leadgen_enabled, c.leadgen_sources_json,
                       (SELECT COUNT(*) FROM campaign_recipients cr WHERE cr.campaign_id=c.id AND cr.status='pending' AND COALESCE(cr.current_step,0)=0) AS pending_s0
                FROM campaigns c
                ORDER BY c.id ASC
                """
            ).fetchall()
        ]
        stats["migration"] = migration_stats
        stats["notes_written"] = notes_written
        stats["backup_path"] = str(backup_path)
    finally:
        conn.close()

    return _build_dump_payload(
        mode="apply_db",
        db_path=db_path,
        items=items,
        stats=stats,
        autopilot="0",
        campaigns_summary=camp_summary,
    )


def _build_dump_payload(
    *,
    mode: str,
    db_path: Path,
    items: Sequence[Mapping[str, Any]],
    stats: Mapping[str, Any],
    autopilot: str,
    campaigns_summary: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    cards: list[dict[str, Any]] = []
    for it in items:
        d = it.get("dossier") or {}
        v3 = it.get("v3_copy") or {}
        cards.append(
            {
                "recipient_id": it.get("id"),
                "lead_id": it.get("lead_id"),
                "campaign_id": it.get("campaign_id"),
                "campaign_name": it.get("campaign_name"),
                "language": v3.get("language") or it.get("_resolved_lang") or "en",
                "username": it.get("username") or "",
                "name": it.get("live_tg_name") or it.get("name") or "",
                "company": it.get("company") or "",
                "website": it.get("website") or "",
                "branch": v3.get("branch") or d.get("branch") or "C",
                "personalization_source": v3.get("personalization_source") or "llm",
                "llm_model": v3.get("llm_model") or "",
                "dossier": d,
                "step1_text": v3.get("step1_text") or "",
                "step2_text": v3.get("step2_text") or "",
                "step3_text": v3.get("step3_text") or "",
            }
        )
    return {
        "mode": mode,
        "generated_at": utc_now(),
        "db_path": str(db_path),
        "outreach_autopilot_enabled": autopilot,
        "stats": dict(stats),
        "campaigns": list(campaigns_summary),
        "post_reply_playbook": POST_REPLY_PLAYBOOK,
        "cards": cards,
    }


def _esc(val: Any) -> str:
    return html_mod.escape(str(val or ""), quote=True)


def render_review_html(payload: Mapping[str, Any], *, max_cards: int = 80) -> str:
    cards = list(payload.get("cards") or [])
    stats = payload.get("stats") or {}
    d_stats = stats.get("dossier") or {}
    c_stats = stats.get("copy") or {}
    b_counts = d_stats.get("branch_counts") or {}
    campaigns = list(payload.get("campaigns") or [])

    # Prioritize Branch A, then Branch B, then Branch C (evenly balanced EN/RU)
    sorted_cards = sorted(
        cards,
        key=lambda x: (
            {"A": 0, "B": 1, "C": 2}.get(str(x.get("branch") or "C"), 3),
            -int((x.get("dossier") or {}).get("score") or 0),
            int(x.get("recipient_id") or 0),
        ),
    )
    shown_cards = sorted_cards[:max_cards] if max_cards > 0 else sorted_cards

    camp_rows = []
    for cm in campaigns:
        if int(cm.get("pending_s0") or 0) == 0 and cm.get("id") not in (22, 26, 27, 28, 3, 4):
            continue
        camp_rows.append(
            f"""
            <tr>
              <td class="mono">#{_esc(cm.get('id'))}</td>
              <td><strong>{_esc(cm.get('name'))}</strong></td>
              <td class="mono">{_esc(cm.get('status'))}</td>
              <td class="mono">{_esc(str(cm.get('language') or '').upper())}</td>
              <td class="mono">{_esc(cm.get('copy_profile'))}</td>
              <td class="num"><strong>{_esc(cm.get('pending_s0'))}</strong></td>
              <td class="small">{_esc(cm.get('leadgen_sources_json') or '[]')}</td>
            </tr>
            """
        )

    card_blocks = []
    for idx, card in enumerate(shown_cards, start=1):
        d = card.get("dossier") or {}
        site = d.get("site") or {}
        px = d.get("pixels") or {}
        meta = d.get("meta_ads") or {}
        app_st = d.get("app_store") or {}
        socials = d.get("social_links") or {}
        br = str(card.get("branch") or "C")
        lang = str(card.get("language") or "en").upper()
        uname = str(card.get("username") or "").strip()
        handle = f"@{uname}" if uname else f"TG ID / phone ({card.get('name') or card.get('company')})"

        px_list = [
            lbl
            for k, lbl in (("meta_pixel", "Meta Pixel"), ("tiktok_pixel", "TikTok Pixel"), ("google_ads", "Google Ads"))
            if px.get(k)
        ]
        angles = [str(a) for a in (meta.get("ad_angles") or []) if str(a).strip()]
        ads_cnt = int(meta.get("active_ads_count") or 0)
        fatigue = meta.get("creative_fatigue_days")
        meta_txt = (
            f"{ads_cnt} active (video {meta.get('video_ads_count', 0)}, static {meta.get('static_ads_count', 0)}"
            + (f", max {fatigue}d" if fatigue is not None else "")
            + ")"
            if ads_cnt > 0
            else "0 active"
        )
        store_txt = (
            f"{app_st.get('app_name') or app_st.get('store_url')} ({app_st.get('rating_count', 0)} reviews)"
            if (app_st.get("app_name") or app_st.get("store_url"))
            else "—"
        )
        soc_txt = ", ".join(f"{k.replace('_url','')}: {v}" for k, v in socials.items() if v) or "—"
        src_badge = (
            '<span class="badge badge-llm">LLM</span>'
            if card.get("personalization_source") == "llm"
            else '<span class="badge badge-fb">Fallback</span>'
        )
        card_blocks.append(
            f"""
            <article class="card">
              <div class="card-head">
                <div>
                  <span class="num-idx">#{idx}</span>
                  <span class="handle">{_esc(handle)}</span>
                  <span class="meta"> · {_esc(card.get('company') or '—')} · {_esc(site.get('domain') or card.get('website') or 'без домена')}</span>
                </div>
                <div class="badges">
                  <span class="badge badge-branch-{_esc(br)}">Ветка {_esc(br)}</span>
                  <span class="badge badge-lang">{_esc(lang)}</span>
                  {src_badge}
                </div>
              </div>
              <div class="dossier-box">
                <div><strong>Оффер сайта (H1/Title):</strong> {_esc(site.get('hero_offer') or site.get('title') or '—')}</div>
                <div><strong>Пиксели:</strong> {_esc(', '.join(px_list) if px_list else 'не найдены')} &nbsp;|&nbsp; <strong>Meta Ads:</strong> {_esc(meta_txt)}</div>
                {f'<div><strong>Рекламные углы:</strong> {_esc(" ; ".join(angles[:2]))}</div>' if angles else ''}
                <div><strong>App Store / Play:</strong> {_esc(store_txt)} &nbsp;|&nbsp; <strong>Соцсети:</strong> {_esc(soc_txt)}</div>
              </div>
              <div class="steps-grid">
                <div class="step-box step1">
                  <div class="step-lbl">Step 1 · День 0</div>
                  <div class="msg-txt">{_esc(card.get('step1_text'))}</div>
                </div>
                <div class="step-box">
                  <div class="step-lbl">Step 2 · +3 дня (72ч)</div>
                  <div class="msg-txt small-txt">{_esc(card.get('step2_text'))}</div>
                </div>
                <div class="step-box">
                  <div class="step-lbl">Step 3 · +7 дней (+96ч)</div>
                  <div class="msg-txt small-txt">{_esc(card.get('step3_text'))}</div>
                </div>
              </div>
            </article>
            """
        )

    playbook = payload.get("post_reply_playbook") or POST_REPLY_PLAYBOOK
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8" />
<title>SoftUGC v3 — Досье и аутрич-цепочки перед запуском</title>
<style>
  @page {{ size: A4; margin: 12mm; }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    color: #111827; background: #fff; font-size: 10.5px; line-height: 1.42; margin: 0;
  }}
  header {{ border-bottom: 2px solid #111827; padding-bottom: 8px; margin-bottom: 12px; }}
  h1 {{ font-size: 18px; margin: 0 0 4px 0; }}
  h2 {{ font-size: 13px; margin: 14px 0 6px 0; border-left: 3px solid #2563eb; padding-left: 8px; }}
  .lead {{ color: #374151; margin: 0; font-size: 11px; }}
  .kpi-row {{ display: flex; gap: 8px; margin: 10px 0 12px 0; }}
  .kpi {{ flex: 1; border: 1px solid #d1d5db; border-radius: 6px; padding: 7px 9px; background: #f9fafb; }}
  .kpi .val {{ font-size: 15px; font-weight: 700; }}
  .kpi .lbl {{ font-size: 9.5px; color: #4b5563; }}
  table {{ width: 100%; border-collapse: collapse; margin: 6px 0 12px 0; font-size: 9.5px; }}
  th, td {{ border: 1px solid #d1d5db; padding: 4px 6px; text-align: left; vertical-align: top; }}
  th {{ background: #f3f4f6; font-weight: 700; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .num {{ text-align: right; }}
  .small {{ font-size: 8.8px; color: #374151; }}
  .playbook {{ border: 1px solid #bfdbfe; background: #eff6ff; border-radius: 6px; padding: 8px 10px; margin-bottom: 12px; break-inside: avoid; }}
  .playbook h3 {{ margin: 0 0 5px 0; font-size: 11.5px; color: #1e3a8a; }}
  .playbook p {{ margin: 3px 0; font-size: 9.8px; }}
  .card {{ border: 1px solid #d1d5db; border-radius: 6px; padding: 8px 10px; margin-bottom: 8px; break-inside: avoid; }}
  .card-head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; margin-bottom: 5px; }}
  .num-idx {{ font-weight: 700; color: #6b7280; margin-right: 4px; }}
  .handle {{ font-weight: 700; color: #1d4ed8; font-size: 11px; }}
  .meta {{ color: #4b5563; font-size: 9.8px; }}
  .badges {{ display: flex; gap: 4px; flex-shrink: 0; }}
  .badge {{ display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 8.8px; font-weight: 700; }}
  .badge-branch-A {{ background: #dcfce7; color: #166534; }}
  .badge-branch-B {{ background: #e0f2fe; color: #075985; }}
  .badge-branch-C {{ background: #f3f4f6; color: #374151; }}
  .badge-lang {{ background: #ede9fe; color: #5b21b6; }}
  .badge-llm {{ background: #dcfce7; color: #166534; }}
  .badge-fb {{ background: #fef3c7; color: #92400e; }}
  .dossier-box {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 4px; padding: 5px 7px; font-size: 9.2px; margin-bottom: 6px; }}
  .steps-grid {{ display: grid; grid-template-columns: 1.3fr 1fr 1fr; gap: 6px; }}
  .step-box {{ border: 1px solid #e5e7eb; border-radius: 4px; padding: 5px 7px; background: #fafafa; }}
  .step-box.step1 {{ background: #ffffff; border-left: 3px solid #2563eb; }}
  .step-lbl {{ font-size: 8.8px; font-weight: 700; color: #475569; margin-bottom: 3px; text-transform: uppercase; }}
  .msg-txt {{ white-space: pre-wrap; font-size: 9.6px; color: #111827; }}
  .small-txt {{ font-size: 8.7px; color: #334155; }}
</style>
</head>
<body>
  <header>
    <h1>SoftUGC v3 — Финальное ревью: 4-слойное досье + Step 1 / Step 2 / Step 3</h1>
    <p class="lead">Режим: <strong>{_esc(payload.get('mode'))}</strong> · Автопилот: <strong>ВЫКЛ ({_esc(payload.get('outreach_autopilot_enabled', '0'))})</strong> · Показано карточек: <strong>{len(shown_cards)} из {len(cards)}</strong> · Tier-1 органика · RU строго на «вы»</p>
  </header>

  <div class="kpi-row">
    <div class="kpi"><div class="val">{len(cards)}</div><div class="lbl">Всего лидов подготовлено</div></div>
    <div class="kpi"><div class="val">A:{b_counts.get('A',0)} / B:{b_counts.get('B',0)} / C:{b_counts.get('C',0)}</div><div class="lbl">Ветки (Meta Ads / App / Site)</div></div>
    <div class="kpi"><div class="val">{c_stats.get('llm_count',0)} / {len(cards)}</div><div class="lbl">LLM Step 1 (фолбэки: {c_stats.get('fallback_count',0)})</div></div>
    <div class="kpi"><div class="val">${float(d_stats.get('treg_spent_usd') or 0.0):.2f}</div><div class="lbl">Потрачено treg ({d_stats.get('sites_ok',0)} живых сайтов, {d_stats.get('meta_pixels',0)} Meta Pixel)</div></div>
  </div>

  {('<h2>Единая структура кампаний в прод-БД (1 лидген: meta_ads · 1 копирайт: softugc_v3)</h2><table><thead><tr><th>ID</th><th>Кампания</th><th>Статус</th><th>Язык</th><th>Профиль</th><th>Step 0</th><th>Источники</th></tr></thead><tbody>' + ''.join(camp_rows) + '</tbody></table>') if camp_rows else ''}

  <div class="playbook">
    <h3>Плейбук ответа после первого ответа (SLA 15-60 мин)</h3>
    <p><strong>EN «Yes / Interested»:</strong> {_esc((playbook.get('en') or {}).get('yes_interested', ''))}</p>
    <p><strong>EN «How much?»:</strong> {_esc((playbook.get('en') or {}).get('how_much', ''))}</p>
    <p><strong>RU «Да / Интересно»:</strong> {_esc((playbook.get('ru') or {}).get('yes_interested', ''))}</p>
    <p><strong>RU «Сколько стоит?»:</strong> {_esc((playbook.get('ru') or {}).get('how_much', ''))}</p>
  </div>

  <h2>Карточки лидов: [Полное досье] → [Step 1 / Step 2 / Step 3]</h2>
  {''.join(card_blocks)}
</body>
</html>
"""


def render_review_pdf(html_path: Path, pdf_path: Path) -> Path:
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import weasyprint  # type: ignore[import-untyped]

        weasyprint.HTML(filename=str(html_path)).write_pdf(str(pdf_path))
        return pdf_path
    except Exception as exc:
        logger.info("WeasyPrint unavailable/failed (%s), trying headless Chrome", exc)

    chrome_bin = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not Path(chrome_bin).is_file():
        chrome_bin = shutil.which("google-chrome") or shutil.which("chromium") or ""
    if not chrome_bin:
        raise RuntimeError("Neither WeasyPrint nor Google Chrome found for PDF export")

    subprocess.run(
        [
            chrome_bin,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            f"--print-to-pdf={pdf_path}",
            "--print-to-pdf-no-header",
            html_path.resolve().as_uri(),
        ],
        check=True,
        timeout=90,
    )
    return pdf_path


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Prepare SoftUGC v3 dossiers, outreach sequences & PDF review.")
    p.add_argument("--db", default=str(DEFAULT_DB), help="Path to crm.db (for --canary)")
    p.add_argument("--canary", type=int, default=0, help="Read-only canary count (e.g. 15)")
    p.add_argument("--apply-db", default="", help="Path to crm.db to backup, consolidate, enrich and update")
    p.add_argument("--from-json", default="", help="Render HTML/PDF from an existing JSON dump")
    p.add_argument("--out-dir", default="", help="Output directory for JSON/HTML/PDF")
    p.add_argument("--pdf-out", default="", help="Optional explicit PDF output path")
    p.add_argument("--cache", default=str(DEFAULT_DOSSIER_CACHE_PATH), help="Disk dossier cache JSON path")
    p.add_argument("--max-treg-usd", type=float, default=8.0, help="Hard USD budget cap for treg calls")
    p.add_argument("--max-workers", type=int, default=6, help="Worker concurrency")
    p.add_argument("--no-treg", action="store_true", help="Disable treg Meta Ad Library calls")
    p.add_argument("--no-llm", action="store_true", help="Use deterministic SoftUGC v3 copy (no LLM calls)")
    p.add_argument("--render-pdf", action="store_true", help="Render PDF alongside HTML")
    p.add_argument("--max-pdf-cards", type=int, default=80, help="Max lead cards in HTML/PDF (0=all)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    _load_dotenv_if_needed()
    args = _build_parser().parse_args(argv)

    out_dir = Path(args.out_dir) if args.out_dir else (ROOT / "data" / "leadgen_state")
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = Path(args.cache)

    if args.from_json:
        payload = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        html_path = out_dir / "softugc-v3-outreach-review.html"
        html_path.write_text(
            render_review_html(payload, max_cards=args.max_pdf_cards), encoding="utf-8"
        )
        pdf_target = Path(args.pdf_out) if args.pdf_out else (out_dir / "softugc-v3-outreach-review.pdf")
        render_review_pdf(html_path, pdf_target)
        print(json.dumps({"ok": True, "html": str(html_path), "pdf": str(pdf_target)}))
        return 0

    if args.apply_db:
        clamped_treg_usd = min(10.0, max(0.0, float(args.max_treg_usd)))
        payload = run_apply_db(
            db_path=Path(args.apply_db),
            cache_path=cache_path,
            max_treg_usd=clamped_treg_usd,
            allow_treg=not args.no_treg,
            use_llm=not args.no_llm,
            max_workers=int(args.max_workers),
        )
        dump_name = "softugc_v3_apply_dump.json"
    elif args.canary > 0:
        clamped_in = min(10.0, max(0.0, float(args.max_treg_usd)))
        cap_treg = min(clamped_in, 2.0) if args.max_treg_usd == 8.0 else clamped_in
        payload = run_canary(
            db_path=Path(args.db),
            limit=int(args.canary),
            cache_path=cache_path,
            max_treg_usd=cap_treg,
            allow_treg=not args.no_treg,
            use_llm=not args.no_llm,
            max_workers=int(args.max_workers),
        )
        dump_name = "softugc_v3_canary_dump.json"
    else:
        raise SystemExit("Specify --canary N, --apply-db <path>, or --from-json <path>")

    dump_path = out_dir / dump_name
    dump_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    html_path = out_dir / "softugc-v3-outreach-review.html"
    html_path.write_text(
        render_review_html(payload, max_cards=args.max_pdf_cards), encoding="utf-8"
    )
    out_summary: dict[str, Any] = {
        "ok": True,
        "mode": payload["mode"],
        "dump": str(dump_path),
        "html": str(html_path),
        "stats": payload["stats"],
    }
    if args.render_pdf or args.pdf_out:
        pdf_target = Path(args.pdf_out) if args.pdf_out else (out_dir / "softugc-v3-outreach-review.pdf")
        render_review_pdf(html_path, pdf_target)
        out_summary["pdf"] = str(pdf_target)
    print(json.dumps(out_summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
