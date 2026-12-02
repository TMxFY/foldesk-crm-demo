#!/usr/bin/env python3
"""Backfill & Rescue CLI: recover LLM-errored quarantined leads and bridge email/phone leads into TG/WA.

Three composable, dry-run-by-default modes:
1. ``--rescue-quarantine <path>``: extracts deduplicated rows from ``quarantined_unqualified.jsonl``
   whose ``quarantine_reason`` starts with ``llm_batch_error:`` and re-qualifies them via the active
   LLM gateway (Kie.ai / Relay Fast) without re-spending Treg discovery credits.
2. ``--phones-to-tg --db <crm.db>``: resolves leads in ``crm.db`` that already have a ``phone``
   but no ``username`` for $0 via isolated ``phone_checker_*.session`` Telegram ImportContacts.
3. ``--email-to-phone --db <crm.db>``: converts email-only leads (no ``username``, no ``phone``)
   using FREE website/TG-bridge scraping plus optional sub-1c Treg phone lookups
   (``crawl4ai`` -> ``blitzapi`` -> ``quickenrich`` -> ``leadocean``) under a hard USD cap,
   then runs $0 phone -> TG/WA resolution.
"""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping, Sequence
import contextlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import utc_now
from leadgen.budget_guard import check_and_reserve_budget, record_enrichment_spend
from leadgen.contact_waterfall import (
    COST_BLITZAPI_PHONE_USD,
    COST_CRAWL4AI_PHONE_USD,
    COST_LEADOCEAN_PHONE_USD,
    COST_QUICKENRICH_PHONE_USD,
    _extract_payload_cost,
    _extract_phones_with_hints_from_payload,
    crawl_domain_and_bio_links,
    linkedin_in_url,
    validate_phone_hlr,
)
from leadgen.phone_messenger_resolver import (
    ResolvedMessenger,
    normalize_e164,
    resolve_phones_telegram,
    resolve_phones_whatsapp,
)
from leadgen.tg_identity_bridge import bridge_lead_to_telegram
from leadgen.treg_client import call_status as treg_call_status, check_treg_ready

logger = logging.getLogger(__name__)

_FREEMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "outlook.com",
        "hotmail.com",
        "icloud.com",
        "me.com",
        "proton.me",
        "protonmail.com",
        "mail.ru",
        "yandex.ru",
        "gmx.com",
        "aol.com",
    }
)


def _load_dotenv_if_allowed(env_path: Path) -> None:
    if (os.getenv("CRMTG_E2E_SANDBOX") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    if (os.getenv("CRMTG_SKIP_DOTENV") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


def _atomic_write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = "".join(json.dumps(dict(r), ensure_ascii=False) + "\n" for r in rows)
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def _quarantine_dedup_key(row: Mapping[str, Any]) -> str:
    src = str(row.get("lead_source") or row.get("source") or "").strip().lower()
    for field in ("email", "work_email", "username", "telegram_username", "manual_action_url", "project_url", "website", "url"):
        val = str(row.get(field) or "").strip().lower()
        if val:
            return f"{src}:{field}:{val}"
    comp = str(row.get("company") or row.get("project") or "").strip().lower()
    name = str(row.get("name") or row.get("founder_name") or "").strip().lower()
    return f"{src}:name:{name}@{comp}"


def _clean_quarantine_row(row: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = dict(row)
    for key in ("quarantine_reason", "quarantined_at", "qualified"):
        cleaned.pop(key, None)
    return cleaned


def rescue_quarantined_leads(
    quarantine_path: Path,
    *,
    output_path: Path | None = None,
    batch_size: int = 12,
    qualify_fn: Callable[..., Any] | None = None,
    quarantine_dir: str | None = None,
) -> dict[str, Any]:
    """Extract deduplicated `llm_batch_error:*` rows from quarantine and re-qualify via active LLM."""
    qpath = Path(quarantine_path)
    if not qpath.is_file():
        return {"ok": False, "error": f"missing_quarantine_file:{qpath}", "scanned": 0, "candidates": 0, "rescued": 0}

    scanned = 0
    deduped: dict[str, dict[str, Any]] = {}
    for raw_line in qpath.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        scanned += 1
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        reason = str(row.get("quarantine_reason") or row.get("reject_reason") or row.get("reason") or "").strip()
        if not reason.startswith("llm_batch_error:"):
            continue
        key = _quarantine_dedup_key(row)
        cleaned = _clean_quarantine_row(row)
        existing = deduped.get(key)
        if existing is None or len(json.dumps(cleaned, ensure_ascii=False)) > len(json.dumps(existing, ensure_ascii=False)):
            deduped[key] = cleaned

    candidates = list(deduped.values())
    if not candidates:
        if output_path is not None:
            _atomic_write_jsonl(Path(output_path), [])
        return {"ok": True, "scanned": scanned, "candidates": 0, "rescued": 0, "output_path": str(output_path or "")}

    re_quarantined: list[dict[str, Any]] = []
    if qualify_fn is not None:
        raw_qual = qualify_fn(candidates, batch_size=batch_size, quarantine_out=re_quarantined)
    else:
        from leadgen.tg_llm_qualify import qualify_loaded

        eff_qdir = quarantine_dir or str(qpath.parent / "rescue_quarantine")
        raw_qual = qualify_loaded(
            candidates,
            batch_size=max(1, int(batch_size)),
            quarantine_out=re_quarantined,
            quarantine_dir=eff_qdir,
        )

    if isinstance(raw_qual, tuple):
        rescued_rows = [dict(r) for r in (raw_qual[0] or []) if isinstance(r, Mapping)]
        dropped_count = int(raw_qual[1] or 0) if len(raw_qual) > 1 and not re_quarantined else len(re_quarantined)
    else:
        rescued_rows = [dict(r) for r in (raw_qual or []) if isinstance(r, Mapping)]
        dropped_count = len(re_quarantined)

    if output_path is not None:
        _atomic_write_jsonl(Path(output_path), rescued_rows)

    return {
        "ok": True,
        "scanned": scanned,
        "candidates": len(candidates),
        "rescued": len(rescued_rows),
        "dropped": dropped_count,
        "output_path": str(output_path or ""),
    }


def _extract_linkedin_from_lead_row(lead_row: Mapping[str, Any]) -> str:
    direct = linkedin_in_url(str(lead_row.get("manual_action_url") or lead_row.get("url") or ""))
    if direct:
        return direct
    sec_raw = str(lead_row.get("secondary_contact_json") or "").strip()
    if sec_raw:
        try:
            sec_obj = json.loads(sec_raw)
        except json.JSONDecodeError:
            sec_obj = None
        if isinstance(sec_obj, Mapping):
            li = linkedin_in_url(str(sec_obj.get("founder_linkedin") or sec_obj.get("linkedin_url") or ""))
            if li:
                return li
            for alt in sec_obj.get("alternates") or ():
                if isinstance(alt, Mapping):
                    alt_li = linkedin_in_url(str(alt.get("founder_linkedin") or alt.get("linkedin_url") or ""))
                    if alt_li:
                        return alt_li
    return ""


def _infer_domain_from_lead_row(lead_row: Mapping[str, Any]) -> str:
    dom = str(lead_row.get("company_domain") or "").strip().lower()
    if dom:
        return dom
    email = str(lead_row.get("email") or "").strip().lower()
    if "@" in email:
        edom = email.split("@", 1)[1].strip()
        if edom and edom not in _FREEMAIL_DOMAINS:
            return edom
    return ""


def _lookup_cheap_phone_for_lead(
    *,
    linkedin_url: str,
    full_name: str,
    domain: str,
    email: str,
    treg_fn: Callable[..., Any],
    remaining_usd: float,
    budget_guard_fn: Callable[..., Any] | None,
    cost_record_fn: Callable[..., Any] | None,
    lead_key: str,
) -> tuple[str, float, list[str]]:
    """Query only sub-1c explicit phone providers (misses are $0 on Treg)."""
    spent = 0.0
    providers_used: list[str] = []
    name_parts = [p for p in full_name.strip().split(None, 1) if p]

    if linkedin_url:
        c4_query: dict[str, str] = {"linkedin": linkedin_url}
    elif full_name and domain:
        c4_query = {"name": full_name, "domain": domain}
    else:
        c4_query = {"email": email}

    steps: list[tuple[str, float, dict[str, Any]]] = [
        ("crawl4ai.people.phone.find", COST_CRAWL4AI_PHONE_USD, {"method": "GET", "query": c4_query}),
    ]
    if linkedin_url:
        steps.append(
            (
                "blitzapi.people.phone.find",
                COST_BLITZAPI_PHONE_USD,
                {"method": "POST", "data": {"person_linkedin_url": linkedin_url}},
            )
        )
    if linkedin_url:
        steps.append(
            ("quickenrich.people.phone.find", COST_QUICKENRICH_PHONE_USD, {"method": "GET", "query": {"linkedin_url": linkedin_url}})
        )
    elif len(name_parts) == 2 and domain:
        steps.append(
            (
                "quickenrich.people.phone.find",
                COST_QUICKENRICH_PHONE_USD,
                {"method": "GET", "query": {"company_url": domain, "first_name": name_parts[0], "last_name": name_parts[1]}},
            )
        )
    if linkedin_url:
        steps.append(
            ("leadocean.people.phone.find", COST_LEADOCEAN_PHONE_USD, {"method": "GET", "query": {"linkedin_url": linkedin_url}})
        )

    for ep, est_cost, call_kw in steps:
        rem = max(0.0, remaining_usd - spent)
        if rem + 1e-9 < est_cost:
            continue
        if budget_guard_fn is not None:
            allowed = budget_guard_fn("treg", ep, est_cost)
            ok = bool(allowed[0]) if isinstance(allowed, tuple) else bool(allowed)
            if not ok:
                continue
        try:
            raw_res = treg_fn(ep, **call_kw)
        except Exception:
            raw_res = None
        if isinstance(raw_res, tuple):
            status = raw_res[0]
            body = raw_res[1] if len(raw_res) > 1 else None
            explicit_cost = raw_res[2] if len(raw_res) > 2 else None
            if status == 402:
                break
            payload = body
        else:
            payload = raw_res
            explicit_cost = None
        cands = _extract_phones_with_hints_from_payload(payload)
        call_cost = (
            round(float(explicit_cost), 6)
            if explicit_cost is not None and float(explicit_cost) > 0
            else (
                _extract_payload_cost(payload, est_cost)
                if (cands or _extract_payload_cost(payload, 0.0) > 0)
                else 0.0
            )
        )
        if call_cost > 0:
            spent = round(spent + call_cost, 6)
            if cost_record_fn is not None:
                cost_record_fn(
                    provider="treg",
                    endpoint=ep,
                    lead_key=lead_key,
                    cost_usd=call_cost,
                    hit=bool(cands),
                )
        for cand_phone, line_hint in cands:
            hlr = validate_phone_hlr(cand_phone, treg_fn=treg_fn)
            if hlr.get("keep"):
                providers_used.append(ep)
                return str(hlr["phone"]), spent, providers_used
    return "", spent, providers_used


def _resolve_phones_via_tg_and_wa(
    conn: sqlite3.Connection,
    phones: list[str],
    *,
    sessions_dir: Path | None = None,
    batch_size: int = 15,
    daily_limit: int = 120,
    tg_checker_client: Any = None,
    wa_gateway: Any = None,
    wa_session_path: str | None = None,
) -> tuple[dict[str, ResolvedMessenger], dict[str, ResolvedMessenger]]:
    from leadgen.vps_autonomous_replenish import (
        _run_tg_checker_pool,
        find_connected_wa_session,
        find_phone_checker_sessions,
    )

    unique = list(dict.fromkeys(p for p in (normalize_e164(x) for x in phones) if p))
    if not unique:
        return {}, {}

    tg_results: dict[str, ResolvedMessenger] = {}
    if tg_checker_client is not None:
        tg_results = (
            asyncio.run(
                resolve_phones_telegram(
                    tg_checker_client,
                    unique,
                    batch_size=batch_size,
                    daily_limit=daily_limit,
                    pause_s=0.0,
                    is_checker_session=True,
                )
            )
            or {}
        )
    else:
        checker_sessions = find_phone_checker_sessions(conn, sessions_dir)
        if checker_sessions:
            tg_results = _run_tg_checker_pool(
                checker_sessions,
                unique,
                batch_size=batch_size,
                daily_limit=daily_limit,
            )

    wa_results: dict[str, ResolvedMessenger] = {}
    eff_wa_sess = str(wa_session_path or "").strip() or find_connected_wa_session(conn)
    active_gw = wa_gateway
    if active_gw is None and eff_wa_sess and Path(eff_wa_sess).exists():
        try:
            from app.whatsapp_gateway import WhatsAppGateway

            active_gw = WhatsAppGateway()
        except Exception:
            active_gw = None
    if eff_wa_sess and active_gw is not None:
        wa_results = asyncio.run(resolve_phones_whatsapp(active_gw, eff_wa_sess, unique)) or {}

    return tg_results, wa_results


def _persist_lead_messenger_fields(
    conn: sqlite3.Connection,
    lead_id: int,
    *,
    phone: str = "",
    username: str = "",
    telegram_user_id: int | None = None,
    now: str = "",
) -> None:
    """Safely update phone/username/manual_action_url and optional telegram_user_id without index crashes."""
    ts = now or utc_now()
    clean_phone = str(phone or "").strip()
    clean_u = str(username or "").strip().lstrip("@")
    manual_wa = f"https://wa.me/{clean_phone.lstrip('+')}" if (clean_phone and not clean_u) else ""

    if clean_phone or clean_u:
        conn.execute(
            """
            UPDATE leads
            SET phone = CASE WHEN ? != '' AND TRIM(COALESCE(phone, '')) = '' THEN ? ELSE phone END,
                username = CASE WHEN ? != '' AND TRIM(COALESCE(username, '')) = '' THEN ? ELSE username END,
                manual_action_url = CASE
                    WHEN ? != '' AND TRIM(COALESCE(manual_action_url, '')) = '' THEN ?
                    ELSE manual_action_url
                END,
                provider = CASE
                    WHEN ? != '' AND TRIM(COALESCE(provider, '')) = '' THEN 'telegram'
                    ELSE provider
                END,
                updated_at = ?
            WHERE id = ?
            """,
            (clean_phone, clean_phone, clean_u, clean_u, manual_wa, manual_wa, clean_u, ts, int(lead_id)),
        )
    if telegram_user_id is not None:
        conn.execute("SAVEPOINT sp_tg_uid")
        try:
            conn.execute(
                """
                UPDATE leads
                SET telegram_user_id = COALESCE(telegram_user_id, ?),
                    updated_at = ?
                WHERE id = ?
                """,
                (int(telegram_user_id), ts, int(lead_id)),
            )
            conn.execute("RELEASE SAVEPOINT sp_tg_uid")
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK TO SAVEPOINT sp_tg_uid")
            conn.execute("RELEASE SAVEPOINT sp_tg_uid")


def backfill_phones_to_tg(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    limit: int = 120,
    batch_size: int = 15,
    daily_limit: int = 120,
    sessions_dir: Path | None = None,
    tg_checker_client: Any = None,
    wa_gateway: Any = None,
    wa_session_path: str | None = None,
) -> dict[str, Any]:
    """Resolve existing phone leads without TG username via $0 ImportContacts and optionally persist."""
    from leadgen.vps_autonomous_replenish import _is_real_personal_tg_handle

    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT id, phone, username, telegram_user_id, provider, name, company
        FROM leads
        WHERE TRIM(COALESCE(phone, '')) != ''
          AND TRIM(COALESCE(username, '')) = ''
          AND COALESCE(status, 'new') != 'lost'
        ORDER BY id DESC
        LIMIT ?
        """,
        (max(1, int(limit)),),
    ).fetchall()

    phone_to_leads: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        e164 = normalize_e164(str(row["phone"] or ""))
        if e164:
            phone_to_leads.setdefault(e164, []).append(dict(row))

    tg_results, wa_results = _resolve_phones_via_tg_and_wa(
        conn,
        list(phone_to_leads.keys()),
        sessions_dir=sessions_dir,
        batch_size=batch_size,
        daily_limit=daily_limit,
        tg_checker_client=tg_checker_client,
        wa_gateway=wa_gateway,
        wa_session_path=wa_session_path,
    )

    matched_leads: list[dict[str, Any]] = []
    wa_confirmed = 0
    for e164, lead_list in phone_to_leads.items():
        tg_res = tg_results.get(e164)
        wa_res = wa_results.get(e164)
        if wa_res and wa_res.whatsapp_exists:
            wa_confirmed += 1
        if tg_res and tg_res.telegram_username and _is_real_personal_tg_handle(tg_res.telegram_username):
            clean_u = tg_res.telegram_username.strip().lstrip("@")
            for ld in lead_list:
                matched_leads.append(
                    {
                        "lead_id": int(ld["id"]),
                        "phone": e164,
                        "username": clean_u,
                        "telegram_user_id": tg_res.telegram_user_id,
                    }
                )
                if apply:
                    _persist_lead_messenger_fields(
                        conn,
                        int(ld["id"]),
                        username=clean_u,
                        telegram_user_id=tg_res.telegram_user_id,
                        now=utc_now(),
                    )
    if apply and matched_leads:
        conn.commit()

    return {
        "ok": True,
        "mode": "phones_to_tg",
        "apply": bool(apply),
        "leads_scanned": len(rows),
        "unique_phones": len(phone_to_leads),
        "tg_matched": len(matched_leads),
        "wa_confirmed": wa_confirmed,
        "samples": matched_leads[:10],
    }


def backfill_email_to_messenger(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    allow_paid: bool = False,
    max_usd: float = 1.0,
    limit: int = 50,
    treg_fn: Callable[..., Any] | None = None,
    http_get_fn: Callable[..., Any] | None = None,
    bridge_fn: Callable[..., Any] | None = None,
    sessions_dir: Path | None = None,
    tg_checker_client: Any = None,
    wa_gateway: Any = None,
    wa_session_path: str | None = None,
) -> dict[str, Any]:
    """Convert email-only leads into TG/WA via free crawl/bridge + optional sub-1c phone lookup."""
    from leadgen.vps_autonomous_replenish import _is_real_personal_tg_handle

    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT id, name, company, company_domain, email, url, manual_action_url,
               secondary_contact_json, provider
        FROM leads
        WHERE TRIM(COALESCE(email, '')) != ''
          AND TRIM(COALESCE(username, '')) = ''
          AND TRIM(COALESCE(phone, '')) = ''
          AND COALESCE(status, 'new') != 'lost'
        ORDER BY id DESC
        LIMIT ?
        """,
        (max(1, int(limit)),),
    ).fetchall()

    eff_treg = treg_fn or treg_call_status
    can_pay = bool(allow_paid) and (treg_fn is not None or check_treg_ready())
    spent_total = 0.0
    discovered_phones: dict[int, str] = {}
    discovered_tg: dict[int, str] = {}
    discovered_tg_uids: dict[int, int] = {}
    free_site_hits = 0
    paid_phone_hits = 0

    def _bridge_site_fetch(domain: str) -> str:
        clean = str(domain or "").strip().lower().removeprefix("www.").strip("/")
        if not clean or "." not in clean or http_get_fn is None:
            return ""
        try:
            res = http_get_fn(f"https://{clean}")
        except Exception:
            return ""
        if isinstance(res, str):
            return res
        return str(getattr(res, "text", "") or "")

    def _guard(provider: str, endpoint: str, est_cost: float) -> bool:
        if spent_total + est_cost > float(max_usd) + 1e-9:
            return False
        ok, _ = check_and_reserve_budget(conn, provider=provider, estimated_cost=est_cost)
        return ok

    def _rec(*, provider: str, endpoint: str, lead_key: str, cost_usd: float, hit: bool) -> None:
        record_enrichment_spend(
            conn,
            provider=provider,
            endpoint=endpoint,
            lead_key=lead_key,
            cost_usd=cost_usd,
            hit=hit,
        )

    for r in rows:
        ld = dict(r)
        lid = int(ld["id"])
        dom = _infer_domain_from_lead_row(ld)
        li_url = _extract_linkedin_from_lead_row(ld)
        full_name = str(ld.get("name") or "").strip()
        site_url = f"https://{dom}" if dom else str(ld.get("url") or "").strip()

        # Stage A ($0): website scrape + free t.me bridge
        if site_url and site_url.startswith("http"):
            try:
                crawled = crawl_domain_and_bio_links(
                    site_url,
                    extra_links=([li_url] if li_url else ()),
                    http_get_fn=http_get_fn,
                )
            except Exception:
                crawled = {}
            if not li_url and isinstance(crawled, Mapping) and crawled.get("founder_linkedin"):
                li_url = str(crawled.get("founder_linkedin") or "").strip()
            c_tg = str(crawled.get("telegram_username") or "").strip().lstrip("@")
            c_wa = normalize_e164(str(crawled.get("whatsapp") or ""))
            if c_tg and _is_real_personal_tg_handle(c_tg):
                discovered_tg[lid] = c_tg
                free_site_hits += 1
                continue
            if c_wa:
                discovered_phones[lid] = c_wa
                free_site_hits += 1
                continue

        if site_url or full_name:
            try:
                lead_payload = {
                    "name": full_name,
                    "company": ld.get("company") or "",
                    "project_url": site_url,
                    "company_domain": dom,
                }
                if bridge_fn is not None:
                    bridged = bridge_fn(lead_payload)
                elif http_get_fn is not None:
                    bridged = bridge_lead_to_telegram(
                        lead_payload,
                        allow_paid=False,
                        fetch_site_fn=_bridge_site_fetch,
                        tme_fetch_fn=lambda *a, **kw: None,
                        search_fn=lambda *a, **kw: [],
                    )
                else:
                    bridged = bridge_lead_to_telegram(lead_payload, allow_paid=False)
            except Exception:
                bridged = {}
            b_tg = str(bridged.get("username") or bridged.get("telegram_username") or "").strip().lstrip("@")
            if b_tg and _is_real_personal_tg_handle(b_tg):
                discovered_tg[lid] = b_tg
                free_site_hits += 1
                continue

        # Stage B (optional sub-1c phone lookup under strict --max-usd cap)
        if can_pay and (spent_total + COST_CRAWL4AI_PHONE_USD <= float(max_usd) + 1e-9):
            rem = max(0.0, float(max_usd) - spent_total)
            phone_found, step_spent, _used = _lookup_cheap_phone_for_lead(
                linkedin_url=li_url,
                full_name=full_name,
                domain=dom,
                email=str(ld.get("email") or ""),
                treg_fn=eff_treg,
                remaining_usd=rem,
                budget_guard_fn=_guard,
                cost_record_fn=_rec,
                lead_key=f"backfill:{lid}",
            )
            spent_total = round(spent_total + step_spent, 6)
            if phone_found:
                discovered_phones[lid] = phone_found
                paid_phone_hits += 1

    # Stage C ($0): check discovered phones against TG & WA
    tg_from_phone, wa_from_phone = _resolve_phones_via_tg_and_wa(
        conn,
        list(discovered_phones.values()),
        sessions_dir=sessions_dir,
        tg_checker_client=tg_checker_client,
        wa_gateway=wa_gateway,
        wa_session_path=wa_session_path,
    )
    tg_via_phone_hits = 0
    wa_via_phone_hits = 0
    for lid, e164 in list(discovered_phones.items()):
        tg_m = tg_from_phone.get(e164)
        wa_m = wa_from_phone.get(e164)
        if tg_m and tg_m.telegram_username and _is_real_personal_tg_handle(tg_m.telegram_username):
            discovered_tg[lid] = tg_m.telegram_username.strip().lstrip("@")
            if tg_m.telegram_user_id is not None:
                discovered_tg_uids[lid] = int(tg_m.telegram_user_id)
            tg_via_phone_hits += 1
        if wa_m and wa_m.whatsapp_exists:
            wa_via_phone_hits += 1

    if apply and (discovered_phones or discovered_tg):
        now = utc_now()
        for lid in sorted(set(discovered_phones.keys()) | set(discovered_tg.keys())):
            _persist_lead_messenger_fields(
                conn,
                lid,
                phone=discovered_phones.get(lid, ""),
                username=discovered_tg.get(lid, ""),
                telegram_user_id=discovered_tg_uids.get(lid),
                now=now,
            )
        conn.commit()

    return {
        "ok": True,
        "mode": "email_to_messenger",
        "apply": bool(apply),
        "allow_paid": bool(can_pay),
        "leads_scanned": len(rows),
        "spent_usd": round(spent_total, 6),
        "free_site_or_bridge_hits": free_site_hits,
        "paid_phone_hits": paid_phone_hits,
        "phones_found": len(discovered_phones),
        "tg_found": len(discovered_tg),
        "tg_via_phone_hits": tg_via_phone_hits,
        "wa_via_phone_hits": wa_via_phone_hits,
    }


def main(argv: Sequence[str] | None = None) -> int:
    _load_dotenv_if_allowed(ROOT / ".env")
    parser = argparse.ArgumentParser(
        description="Rescue LLM-errored quarantined leads and bridge email/phone leads to TG/WA.",
    )
    parser.add_argument("--rescue-quarantine", default="", help="Path to quarantined_unqualified.jsonl")
    parser.add_argument("--output", default="", help="Destination JSONL path for rescued qualified leads")
    parser.add_argument("--batch-size", type=int, default=12, help="LLM batch size for --rescue-quarantine")
    parser.add_argument("--phones-to-tg", action="store_true", help="Resolve existing phone leads without TG via $0 checker")
    parser.add_argument("--email-to-phone", action="store_true", help="Bridge email-only leads to phone/TG/WA")
    parser.add_argument("--db", default=os.getenv("CRMTG_DB_PATH", "data/crm.db"), help="SQLite crm.db path")
    parser.add_argument("--apply", action="store_true", help="Persist DB updates (default is dry-run)")
    parser.add_argument("--allow-paid", action="store_true", help="Enable sub-1c Treg phone calls in --email-to-phone")
    parser.add_argument("--max-usd", type=float, default=1.0, help="Hard USD spend cap for --email-to-phone")
    parser.add_argument("--limit", type=int, default=100, help="Max DB rows to scan per run")
    parser.add_argument("--daily-limit", type=int, default=120, help="TG ImportContacts daily cap")
    args = parser.parse_args(argv)

    results: list[dict[str, Any]] = []
    if args.rescue_quarantine:
        qpath = Path(args.rescue_quarantine)
        out_p = Path(args.output) if args.output else qpath.with_name("rescued_qualified.jsonl")
        results.append(
            rescue_quarantined_leads(
                qpath,
                output_path=out_p,
                batch_size=max(1, int(args.batch_size)),
            )
        )

    if args.phones_to_tg or args.email_to_phone:
        db_path = Path(args.db)
        if not db_path.is_file():
            print(json.dumps({"ok": False, "error": f"db_not_found:{db_path}"}))
            return 1
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=15.0)) as conn:
            conn.row_factory = sqlite3.Row
            if args.phones_to_tg:
                results.append(
                    backfill_phones_to_tg(
                        conn,
                        apply=bool(args.apply),
                        limit=max(1, int(args.limit)),
                        daily_limit=max(1, int(args.daily_limit)),
                    )
                )
            if args.email_to_phone:
                results.append(
                    backfill_email_to_messenger(
                        conn,
                        apply=bool(args.apply),
                        allow_paid=bool(args.allow_paid),
                        max_usd=max(0.0, float(args.max_usd)),
                        limit=max(1, int(args.limit)),
                    )
                )

    if not results:
        parser.print_help()
        return 1

    print(json.dumps(results[0] if len(results) == 1 else {"results": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
