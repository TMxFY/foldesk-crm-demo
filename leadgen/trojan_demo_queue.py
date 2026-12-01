"""Trojan Horse 10-sec AI UGC Micro-Demo Batch Preview-Approval Gate (Tier-1 Whales ICP >= 88).

Sacred invariants:
- Strictly Tier-1 Whales (`icp_score >= 88`).
- Hard daily cap `max_daily_approved = 15`.
- Strictly ZERO unapproved auto-send (enforced both in Python logic and SQLite CHECK `auto_send = 0`).
- Sacred Rule 1: Strictly SoftUGC branding (zero legacy brand tokens).
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
import sqlite3
from typing import Any, Mapping
from urllib.parse import urlparse

from app.db import as_dict, utc_now
from app.events import ensure_events_table, record_lead_event
from app.warmbly_bridge import has_creatoros_brand, is_lead_globally_stopped

TROJAN_MIN_ICP_SCORE = 88
MAX_DAILY_APPROVED = 15
TROJAN_AUTO_SEND_ALLOWED = False

_VALID_DECISIONS = frozenset({"approved", "rejected"})
_BLOCKED_LOW_LTV_SOURCES = frozenset(
    {
        "dexscreener_boosts",
        "dexscreener",
        "pump_fun",
        "pumpfun",
        "memecoin",
        "rootdata_funded",
        "kwork",
        "profi_ru",
        "hh_ru",
        "upwork",
        "tg_jobs",
        "freelance",
        "ofm_groups",
    }
)
_BLOCKED_LOW_LTV_KEYWORDS: tuple[str, ...] = (
    "memecoin",
    "meme coin",
    "pump.fun",
    "pumpfun",
    "dexscreener",
    "shitcoin",
    "rugpull",
    "bonding curve",
    "presale token",
    "token launch",
    "airdrop",
    "solana meme",
    "smm agency",
    "ugc agency",
    "video editing agency",
    "clipping agency",
    "marketing agency",
    "creative agency",
    "content agency",
    "freelance",
    "freelancer",
    "solo creator",
    "onlyfans agency",
    "ofm agency",
    "dropshipping",
)
_GENERIC_COMPANY_NAMES = frozenset(
    {"unknown", "n/a", "na", "none", "null", "tbd", "test", "brand", "company", "your brand", "stealth"}
)
_FREEMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "hotmail.com",
        "outlook.com",
        "live.com",
        "icloud.com",
        "me.com",
        "mail.ru",
        "bk.ru",
        "inbox.ru",
        "list.ru",
        "yandex.ru",
        "yandex.com",
        "proton.me",
        "protonmail.com",
        "aol.com",
    }
)
_NON_BRAND_WEBSITE_HOSTS = frozenset(
    {
        "t.me",
        "telegram.me",
        "telegram.dog",
        "dexscreener.com",
        "pump.fun",
        "linktr.ee",
        "beacons.ai",
        "x.com",
        "twitter.com",
        "instagram.com",
        "tiktok.com",
        "facebook.com",
        "youtube.com",
        "linkedin.com",
    }
)


def _extract_valid_brand_host(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    candidate = url if "://" in url else f"https://{url}"
    try:
        host = (urlparse(candidate).hostname or "").strip().lower().removeprefix("www.")
    except Exception:
        return ""
    if not host or "." not in host or " " in host:
        return ""
    if any(host == bad or host.endswith(f".{bad}") for bad in _NON_BRAND_WEBSITE_HOSTS):
        return ""
    return host


def _extract_corporate_email_domain(raw_email: str) -> str:
    em = str(raw_email or "").strip().lower()
    if "@" not in em or " " in em:
        return ""
    domain = em.rsplit("@", 1)[-1].strip().removeprefix("www.")
    if not domain or "." not in domain:
        return ""
    if domain in _FREEMAIL_DOMAINS:
        return ""
    return domain


def _evaluate_trojan_brand_quality(
    *,
    company: str,
    website_candidates: tuple[str, ...],
    email: str,
    sources: tuple[str, ...],
    category: str,
    context_texts: tuple[str, ...],
) -> tuple[bool, str, str]:
    """Strict high-LTV brand gate: allow real scalable brands only, reject memecoins/agencies/no-domain leads."""
    comp_clean = company.strip()
    comp_low = comp_clean.lower()
    if (
        len(comp_clean) < 2
        or comp_low in _GENERIC_COMPANY_NAMES
        or comp_clean.startswith("@")
        or comp_low.startswith(("http://", "https://", "t.me/"))
    ):
        return False, "low_quality_company_name", ""

    for src in sources:
        src_low = str(src or "").strip().lower()
        if not src_low:
            continue
        if src_low in _BLOCKED_LOW_LTV_SOURCES or src_low.startswith(("dexscreener", "pumpfun", "pump_fun", "memecoin")):
            return False, f"blocked_low_ltv_source:{src_low}", ""

    cleaned_sites = tuple(str(s or "").strip() for s in website_candidates if str(s or "").strip())
    blob = " ".join(part for part in (comp_clean, category, *cleaned_sites, *context_texts) if part).lower()
    for kw in _BLOCKED_LOW_LTV_KEYWORDS:
        if kw in blob:
            return False, f"blocked_low_ltv_keyword:{kw}", ""

    best_site = ""
    for raw_site in cleaned_sites:
        if _extract_valid_brand_host(raw_site):
            best_site = raw_site
            break
    corp_domain = _extract_corporate_email_domain(email)
    if not best_site and not corp_domain:
        return False, "missing_verified_brand_website", ""

    return True, "ok", best_site


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def ensure_trojan_demo_table(conn: sqlite3.Connection) -> None:
    """Create the SQLite Trojan 10s demo preview-approval queue idempotently."""
    ensure_events_table(conn)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trojan_demo_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
            company TEXT NOT NULL,
            website TEXT,
            contact_handle TEXT,
            channel TEXT NOT NULL DEFAULT 'telegram',
            icp_score REAL NOT NULL,
            product_hook TEXT,
            script_10s TEXT NOT NULL,
            demo_video_path TEXT,
            preview_thumbnail_path TEXT,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending', 'approved', 'rejected', 'stopped')
            ),
            decision_note TEXT,
            decided_at TEXT,
            decided_date TEXT,
            auto_send INTEGER NOT NULL DEFAULT 0 CHECK (auto_send = 0),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trojan_status_date ON trojan_demo_queue(status, decided_date)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_trojan_lead ON trojan_demo_queue(lead_id)"
    )


def _parse_icp_score(raw: Any) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _build_default_10s_script(candidate: Mapping[str, Any]) -> str:
    company = str(candidate.get("company") or candidate.get("brand") or "your brand").strip()
    hook = str(candidate.get("product_hook") or candidate.get("their_angle") or "").strip()
    if hook:
        clean_hook = re.sub(r"\s*(?:—|–|--+)\s*", ", ", hook[:90])
        script = (
            f"[0-3s Hook] Stop scrolling if you're looking at {company}: {clean_hook}.\n"
            f"[3-7s Visual] Native 9:16 UGC product cut built for mass short-form testing.\n"
            f"[7-10s Proof] Produced via SoftUGC AI short-form pipeline (10s custom micro-demo)."
        )
    else:
        script = (
            f"[0-3s Hook] Why {company} stands out in your feed right now.\n"
            f"[3-7s Visual] Native 9:16 creator showcase highlighting the hero product.\n"
            f"[7-10s Proof] Custom 10s SoftUGC micro-demo sample built for manual preview."
        )
    return script


def _public_item(row) -> dict[str, Any]:
    d = as_dict(row) or {}
    d["auto_send"] = False
    d["can_send"] = str(d.get("status") or "").lower() == "approved"
    return d


def _count_approved_today(
    conn: sqlite3.Connection,
    today_str: str,
    *,
    exclude_item_id: int | None = None,
) -> int:
    if exclude_item_id is not None:
        row = conn.execute(
            """
            SELECT COUNT(*) FROM trojan_demo_queue
            WHERE status = 'approved' AND decided_date = ? AND id != ?
            """,
            (today_str, int(exclude_item_id)),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT COUNT(*) FROM trojan_demo_queue
            WHERE status = 'approved' AND decided_date = ?
            """,
            (today_str,),
        ).fetchone()
    return int(row[0] or 0) if row else 0


def enqueue_trojan_candidate(
    conn: sqlite3.Connection,
    candidate: Mapping[str, Any],
    *,
    min_icp_score: int = TROJAN_MIN_ICP_SCORE,
) -> dict[str, Any]:
    """Queue a Tier-1 whale (`icp_score >= 88`) for manual 10s micro-demo preview approval.

    Strictly rejects `icp_score < 88`, legacy brand copy, globally stopped leads, and never auto-sends.
    """
    ensure_trojan_demo_table(conn)
    floor_icp = max(int(min_icp_score or TROJAN_MIN_ICP_SCORE), TROJAN_MIN_ICP_SCORE)
    score = _parse_icp_score(candidate.get("icp_score"))
    if score < floor_icp:
        return {
            "ok": False,
            "enqueued": False,
            "reason": "icp_below_tier1_threshold",
            "icp_score": score,
            "min_icp_score": floor_icp,
            "auto_sent": False,
        }

    raw_lid = candidate.get("lead_id")
    try:
        lead_id = int(raw_lid) if raw_lid is not None and str(raw_lid).strip() != "" else None
    except (TypeError, ValueError):
        lead_id = None

    lead_row: dict[str, Any] = {}
    if lead_id is not None:
        try:
            row_db = conn.execute(
                "SELECT company, url, company_domain, email, lead_source, niche, note, description, who_is_summary FROM leads WHERE id = ? LIMIT 1",
                (lead_id,),
            ).fetchone()
            if row_db is not None:
                lead_row = as_dict(row_db) or {}
        except sqlite3.Error:
            lead_row = {}

    company = str(
        candidate.get("company")
        or candidate.get("brand")
        or lead_row.get("company")
        or candidate.get("name")
        or ""
    ).strip()
    if not company:
        return {
            "ok": False,
            "enqueued": False,
            "reason": "missing_company",
            "auto_sent": False,
        }

    email = str(candidate.get("email") or lead_row.get("email") or "").strip()
    website_candidates = (
        str(candidate.get("website") or "").strip(),
        str(candidate.get("url") or "").strip(),
        str(candidate.get("company_domain") or "").strip(),
        str(lead_row.get("url") or "").strip(),
        str(lead_row.get("company_domain") or "").strip(),
    )
    sources = (
        str(candidate.get("lead_source") or "").strip(),
        str(candidate.get("source") or "").strip(),
        str(lead_row.get("lead_source") or "").strip(),
    )
    category_raw = str(candidate.get("category") or lead_row.get("niche") or "").strip()

    stopped, stop_reason = is_lead_globally_stopped(
        conn,
        lead_id=lead_id,
        email=email,
        x_handle=str(candidate.get("x_handle") or ""),
        username=str(candidate.get("username") or candidate.get("contact_handle") or ""),
    )
    if stopped:
        return {
            "ok": False,
            "enqueued": False,
            "reason": f"lead_globally_stopped:{stop_reason}",
            "auto_sent": False,
        }

    product_hook = str(candidate.get("product_hook") or candidate.get("their_angle") or "").strip()
    script_10s = str(candidate.get("script_10s") or "").strip() or _build_default_10s_script(candidate)
    if any(has_creatoros_brand(s) for s in (company, product_hook, script_10s)):
        return {
            "ok": False,
            "enqueued": False,
            "reason": "legacy_brand_forbidden_softugc_only",
            "auto_sent": False,
        }

    ok_quality, quality_reason, resolved_website = _evaluate_trojan_brand_quality(
        company=company,
        website_candidates=website_candidates,
        email=email,
        sources=sources,
        category=category_raw,
        context_texts=(
            product_hook,
            str(candidate.get("their_angle") or ""),
            str(candidate.get("what_they_do") or ""),
            str(candidate.get("notes") or lead_row.get("note") or ""),
            str(lead_row.get("description") or ""),
            str(lead_row.get("who_is_summary") or ""),
        ),
    )
    if not ok_quality:
        return {
            "ok": False,
            "enqueued": False,
            "reason": quality_reason,
            "auto_sent": False,
        }

    website = resolved_website or next((s for s in website_candidates if s), None)
    contact_handle = (
        str(
            candidate.get("contact_handle")
            or candidate.get("username")
            or candidate.get("x_handle")
            or candidate.get("phone")
            or candidate.get("email")
            or ""
        ).strip()
        or None
    )
    channel = str(candidate.get("channel") or candidate.get("provider") or "telegram").strip().lower() or "telegram"
    demo_video_path = str(candidate.get("demo_video_path") or "").strip() or None
    preview_thumb = str(candidate.get("preview_thumbnail_path") or "").strip() or None

    # Deduplicate active pending/approved queue entries for same lead/company
    dup = None
    if lead_id is not None:
        dup = conn.execute(
            """
            SELECT * FROM trojan_demo_queue
            WHERE lead_id = ? AND status IN ('pending', 'approved')
            ORDER BY id DESC LIMIT 1
            """,
            (lead_id,),
        ).fetchone()
    else:
        dup = conn.execute(
            """
            SELECT * FROM trojan_demo_queue
            WHERE lower(company) = lower(?) AND COALESCE(lower(contact_handle), '') = COALESCE(lower(?), '')
              AND status IN ('pending', 'approved')
            ORDER BY id DESC LIMIT 1
            """,
            (company, contact_handle),
        ).fetchone()
    if dup is not None:
        return {
            "ok": True,
            "enqueued": False,
            "duplicate": True,
            "auto_sent": False,
            "item": _public_item(dup),
        }

    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO trojan_demo_queue (
            lead_id, company, website, contact_handle, channel, icp_score,
            product_hook, script_10s, demo_video_path, preview_thumbnail_path,
            status, auto_send, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)
        """,
        (
            lead_id,
            company,
            website,
            contact_handle,
            channel,
            score,
            product_hook or None,
            script_10s,
            demo_video_path,
            preview_thumb,
            now,
            now,
        ),
    )
    item_id = int(cur.lastrowid)
    if lead_id is not None:
        record_lead_event(
            conn,
            lead_id,
            "trojan_demo_queued",
            f"Добавлен в ручную очередь 10s Trojan демо (ICP {score:.0f})",
            {"trojan_item_id": item_id, "icp_score": score, "auto_send": False},
            created_at=now,
            commit=False,
        )
    conn.commit()
    row = conn.execute("SELECT * FROM trojan_demo_queue WHERE id = ?", (item_id,)).fetchone()
    return {
        "ok": True,
        "enqueued": True,
        "duplicate": False,
        "auto_sent": False,
        "item": _public_item(row),
    }


def list_trojan_preview_queue(
    conn: sqlite3.Connection,
    *,
    status: str | None = "pending",
    limit: int = 50,
    max_daily_approved: int = MAX_DAILY_APPROVED,
) -> dict[str, Any]:
    """List Trojan 10s demo items awaiting human preview approval with daily quota telemetry."""
    ensure_trojan_demo_table(conn)
    cap = min(max(1, int(max_daily_approved or MAX_DAILY_APPROVED)), MAX_DAILY_APPROVED)
    row_limit = max(1, int(limit or 50))
    today = _today_utc()
    approved_today = _count_approved_today(conn, today)

    clean_status = str(status or "").strip().lower() if status is not None else ""
    if clean_status and clean_status != "all":
        rows = conn.execute(
            """
            SELECT * FROM trojan_demo_queue
            WHERE status = ?
            ORDER BY icp_score DESC, id ASC
            LIMIT ?
            """,
            (clean_status, row_limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM trojan_demo_queue
            ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END,
                     icp_score DESC, id ASC
            LIMIT ?
            """,
            (row_limit,),
        ).fetchall()

    items = [_public_item(r) for r in rows]
    return {
        "ok": True,
        "items": items,
        "count": len(items),
        "status_filter": clean_status or "all",
        "approved_today": approved_today,
        "max_daily_approved": cap,
        "remaining_daily_quota": max(0, cap - approved_today),
        "auto_send_enabled": TROJAN_AUTO_SEND_ALLOWED,
    }


def decide_trojan_item(
    conn: sqlite3.Connection,
    item_id: int,
    decision: str,
    note: str = "",
    *,
    max_daily_approved: int = MAX_DAILY_APPROVED,
) -> dict[str, Any]:
    """Record manual human decision (`approved` | `rejected`) enforcing `max_daily_approved <= 15`.

    Never auto-sends on approval; approval only marks the item eligible for manual dispatch.
    """
    ensure_trojan_demo_table(conn)
    clean_decision = str(decision or "").strip().lower()
    if clean_decision not in _VALID_DECISIONS:
        raise ValueError(f"Invalid decision {decision!r}: expected 'approved' or 'rejected'")

    cap = min(max(1, int(max_daily_approved or MAX_DAILY_APPROVED)), MAX_DAILY_APPROVED)
    iid = int(item_id)
    row = conn.execute("SELECT * FROM trojan_demo_queue WHERE id = ? LIMIT 1", (iid,)).fetchone()
    if row is None:
        return {
            "ok": False,
            "error": "item_not_found",
            "item_id": iid,
            "auto_sent": False,
        }

    today = _today_utc()
    approved_today = _count_approved_today(conn, today, exclude_item_id=iid)

    if clean_decision == "approved":
        if approved_today >= cap:
            return {
                "ok": False,
                "error": "daily_approval_cap_reached",
                "reason": "daily_approval_cap_reached",
                "item_id": iid,
                "approved_today": approved_today,
                "max_daily_approved": cap,
                "remaining_daily_quota": 0,
                "auto_sent": False,
                "item": _public_item(row),
            }
        lead_id = row["lead_id"]
        stopped, stop_reason = is_lead_globally_stopped(
            conn,
            lead_id=int(lead_id) if lead_id is not None else None,
            username=row["contact_handle"],
        )
        if stopped:
            return {
                "ok": False,
                "error": "lead_globally_stopped",
                "reason": stop_reason,
                "item_id": iid,
                "approved_today": approved_today,
                "max_daily_approved": cap,
                "auto_sent": False,
                "item": _public_item(row),
            }

    clean_note = re.sub(r"\s+", " ", str(note or "")).strip()[:500]
    now = utc_now()
    conn.execute(
        """
        UPDATE trojan_demo_queue
        SET status = ?,
            decision_note = ?,
            decided_at = ?,
            decided_date = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (clean_decision, clean_note or None, now, today, now, iid),
    )
    if row["lead_id"] is not None:
        record_lead_event(
            conn,
            int(row["lead_id"]),
            f"trojan_demo_{clean_decision}",
            f"10s Trojan демо #{iid}: {clean_decision}",
            {"trojan_item_id": iid, "decision": clean_decision, "note": clean_note, "auto_sent": False},
            created_at=now,
            commit=False,
        )
    conn.commit()

    updated = conn.execute("SELECT * FROM trojan_demo_queue WHERE id = ?", (iid,)).fetchone()
    new_approved_today = _count_approved_today(conn, today)
    return {
        "ok": True,
        "item_id": iid,
        "decision": clean_decision,
        "note": clean_note,
        "approved_today": new_approved_today,
        "max_daily_approved": cap,
        "remaining_daily_quota": max(0, cap - new_approved_today),
        "auto_sent": False,
        "item": _public_item(updated),
    }


def can_dispatch_trojan_item(
    conn: sqlite3.Connection,
    item_id: int,
) -> tuple[bool, str]:
    """Verify an item has explicit human `approved` status and is not globally stopped (ZERO unapproved auto-send)."""
    ensure_trojan_demo_table(conn)
    row = conn.execute(
        "SELECT id, lead_id, status, contact_handle, script_10s FROM trojan_demo_queue WHERE id = ? LIMIT 1",
        (int(item_id),),
    ).fetchone()
    if row is None:
        return False, "item_not_found"
    st = str(row["status"] or "").strip().lower()
    if st != "approved":
        return False, f"unapproved_status:{st}"
    if has_creatoros_brand(row["script_10s"]):
        return False, "legacy_brand_forbidden_softugc_only"
    stopped, stop_reason = is_lead_globally_stopped(
        conn,
        lead_id=int(row["lead_id"]) if row["lead_id"] is not None else None,
        username=row["contact_handle"],
    )
    if stopped:
        return False, f"lead_globally_stopped:{stop_reason}"
    return True, "approved_for_manual_dispatch"
