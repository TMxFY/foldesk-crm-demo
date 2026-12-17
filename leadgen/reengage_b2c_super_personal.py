#!/usr/bin/env python3
"""Super-Personalized B2C Re-Engagement Pipeline (Dry-Run First, Paused Staging).

1. Extracts TG-reachable no-reply / unread / untouched CRM leads (excluding won/lost/replied/OFM).
2. Scores & ranks via Gemini Decision 2 (`gemini-decision-2`, $0.10/1M input, $0 output) down to top B2C finalists.
3. Fetches live site context & calls Claude (`claude-sonnet-5-5`) ONLY on finalists for hyper-personalized SoftUGC copy.
4. `--dry-run` (default) writes JSONL preview + prints samples; `--apply` stages PAUSED RU/EN campaigns (never auto-runs).
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

import requests

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from app.db import connect, utc_now
from app.leads import search_leads
from app.outreach import create_campaign, list_campaigns, preview_outreach_batch

try:
    from gemini_decision import (
        filter_b2c_leads_batch,
        is_gemini_decision_configured,
    )
except ImportError:
    from leadgen.gemini_decision import (
        filter_b2c_leads_batch,
        is_gemini_decision_configured,
    )

try:
    from tg_b2c_audit import deterministic_b2c_audit_reject_reason
except ImportError:
    from leadgen.tg_b2c_audit import deterministic_b2c_audit_reject_reason

try:
    from tg_enrich_leads import fetch_site_profile
except ImportError:
    from leadgen.tg_enrich_leads import fetch_site_profile

try:
    from language_router import detect_lead_language
except ImportError:
    from leadgen.language_router import detect_lead_language

try:
    from relay_route import completions_url, endpoint as relay_endpoint
except ImportError:
    from leadgen.relay_route import completions_url, endpoint as relay_endpoint

REENGAGE_CAMPAIGN_EN = "SoftUGC — Super-Personal Re-engage EN (TG)"
REENGAGE_CAMPAIGN_RU = "SoftUGC — Super-Personal Re-engage RU (TG)"

_OFM_MARKER_RE = re.compile(r"\b(?:ofm|onlyfans|fansly|adult)\b", re.IGNORECASE)
_FORBIDDEN_COPY_RE = re.compile(r"(?:creatoros|\bofm\b|onlyfans)", re.IGNORECASE)


def load_norepliable_tg_leads(
    conn,
    *,
    include_campaign_5: bool = False,
    unread_only: bool = False,
) -> list[dict[str, Any]]:
    """Collect active TG-reachable CRM leads with zero incoming replies across campaigns."""
    leads = search_leads(conn)
    campaigns = list_campaigns(conn, include_recipients=True)

    rec_by_lead: dict[int, list[dict[str, Any]]] = {}
    running_camp_ids = {
        int(c["id"])
        for c in campaigns
        if str(c.get("status") or "").strip().lower() == "running"
    }
    for camp in campaigns:
        cid = int(camp["id"])
        cname = str(camp.get("name") or "")
        for r in camp.get("recipients") or []:
            lid = int(r.get("lead_id") or 0)
            if not lid:
                continue
            rec_by_lead.setdefault(lid, []).append(
                {
                    "campaign_id": cid,
                    "campaign_name": cname,
                    "status": str(r.get("status") or "").lower(),
                    "current_step": int(r.get("current_step") or 0),
                    "read_at": r.get("read_at"),
                    "account_username": r.get("sent_account_username") or r.get("account_username") or "",
                    "account_id": r.get("account_id"),
                }
            )

    out: list[dict[str, Any]] = []
    for raw in leads:
        lid = int(raw["id"])
        st = str(raw.get("status") or "").strip().lower()
        if st in ("won", "lost", "disqualified"):
            continue
        uname = str(raw.get("username") or "").strip().lstrip("@")
        if not uname or uname.lower().endswith("bot"):
            continue
        niche = str(raw.get("niche") or "")
        company = str(raw.get("company") or "")
        note = str(raw.get("note") or "")
        if _OFM_MARKER_RE.search(f"{niche}\n{company}\n{note}"):
            continue
        if int(raw.get("incoming_count") or 0) > 0:
            continue

        if str(raw.get("read_status") or "").strip().lower() == "replied":
            continue

        recs = rec_by_lead.get(lid) or []
        if any(r["status"] == "replied" for r in recs):
            continue
        if any(
            r["campaign_id"] in running_camp_ids and r["status"] in ("pending", "in_progress")
            for r in recs
        ):
            continue

        if deterministic_b2c_audit_reject_reason(
            {
                "name": raw.get("name"),
                "username": uname,
                "bio": note,
                "company": company,
                "project": company,
                "url": raw.get("url"),
                "niche": niche,
            }
        ):
            continue

        sent_recs = [
            r
            for r in recs
            if r["current_step"] > 0 or r["status"] in ("completed", "in_progress")
        ]
        if not sent_recs:
            if unread_only:
                continue
            bucket = "never_contacted"
        else:
            only_c5 = all(r["campaign_id"] == 5 for r in sent_recs)
            any_read = (
                str(raw.get("read_status") or "").strip().lower() == "read"
                or bool(raw.get("last_message_is_read"))
                or any(bool(r.get("read_at")) for r in sent_recs)
            )
            if only_c5:
                if not include_campaign_5:
                    continue
                if unread_only and any_read:
                    continue
                bucket = "campaign5_completed"
            elif any_read:
                if unread_only:
                    continue
                bucket = "read_no_reply"
            else:
                bucket = "unread_no_reply"

        lang = detect_lead_language(
            {
                "name": raw.get("name") or "",
                "bio": note,
                "company": company,
                "niche": niche,
                "url": raw.get("url") or "",
            }
        )
        eff_lang = "ru" if lang == "ru" else "en"
        prior_accounts = sorted(
            {
                str(r.get("account_username") or r.get("account_id") or "").strip()
                for r in sent_recs
                if str(r.get("account_username") or r.get("account_id") or "").strip()
            }
        )
        out.append(
            {
                "lead_id": lid,
                "id": lid,
                "telegram_user_id": raw.get("telegram_user_id"),
                "username": uname,
                "name": str(raw.get("name") or "").strip() or uname,
                "company": company,
                "project": company,
                "niche": niche,
                "category": niche,
                "url": str(raw.get("url") or "").strip(),
                "project_url": str(raw.get("url") or "").strip(),
                "note": note,
                "bio": note,
                "source": str(raw.get("lead_source") or raw.get("source") or "crm"),
                "reengage_bucket": bucket,
                "lang": eff_lang,
                "prior_accounts": prior_accounts,
            }
        )
    return out


def select_and_rank_reengage_finalists(
    candidates: Sequence[Mapping[str, Any]],
    *,
    use_decision2: bool = True,
    min_tier: float = 2.5,
    top_pct: float = 15.0,
    max_finalists: int = 80,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Pre-filter via deterministic + Gemini Decision 2 and keep top ranked B2C finalists."""
    clean: list[dict[str, Any]] = []
    stats = {"input": len(candidates or ()), "deterministic_rejected": 0, "decision2_dropped": 0, "finalists": 0}
    for raw in candidates or ():
        if not isinstance(raw, Mapping):
            continue
        r = dict(raw)
        if _OFM_MARKER_RE.search(f"{r.get('niche', '')}\n{r.get('company', '')}\n{r.get('note', '')}"):
            stats["deterministic_rejected"] += 1
            continue
        if deterministic_b2c_audit_reject_reason(r):
            stats["deterministic_rejected"] += 1
            continue
        clean.append(r)

    if not clean:
        return [], stats

    if use_decision2 and is_gemini_decision_configured():
        d2_kept, d2_drop, d2_st = filter_b2c_leads_batch(clean, mode="audit")
        stats["decision2_dropped"] += len(d2_drop)
        stats["decision2_tokens"] = int(d2_st.get("input_tokens") or 0)
        survivors = []
        for r in d2_kept:
            if not r.get("decision2_error") and float(r.get("decision2_tier") or 0.0) < float(min_tier):
                stats["decision2_dropped"] += 1
                continue
            survivors.append(r)
    else:
        survivors = []
        for r in clean:
            if "decision2_tier" in r and float(r.get("decision2_tier") or 0.0) < float(min_tier):
                stats["decision2_dropped"] += 1
                continue
            survivors.append(r)

    survivors.sort(
        key=lambda r: (
            float(r.get("decision2_tier") or 0.0),
            float(r.get("decision2_b2c_prob") or 0.0),
            1 if str(r.get("url") or r.get("project_url") or "").strip() else 0,
            1 if r.get("reengage_bucket") == "unread_no_reply" else 0,
        ),
        reverse=True,
    )

    pct_val = max(1.0, min(100.0, float(top_pct or 15.0)))
    limit_by_pct = max(1, math.ceil(len(survivors) * (pct_val / 100.0)))
    cap = max(0, int(max_finalists or 0))
    target_n = min(limit_by_pct, cap) if cap > 0 else limit_by_pct
    finalists = survivors[:target_n]
    stats["finalists"] = len(finalists)
    return finalists, stats


def _fallback_personal_dm(row: Mapping[str, Any], *, lang: str) -> str:
    first_name = str(row.get("name") or "").strip().split()[0] if str(row.get("name") or "").strip() else ""
    brand = str(row.get("company") or row.get("project") or row.get("url") or "").strip()
    if lang == "ru":
        greet = f"{first_name}, привет!" if first_name else "Привет!"
        ref = f"по {brand}" if brand else "по вашему продукту"
        return (
            f"{greet} Кратко закидываю без лишних предысторий — в SoftUGC мы делаем массовую AI UGC "
            f"органику для B2C-проектов (183.5M просмотров за 90 дней на нашей собственной сетке Reels/TikTok/Shorts, "
            f"без съёмок и 13–40x дешевле клипперов). Если актуально затестить 3 бесплатных демо-ролика {ref}, скину сюда."
        )
    greet = f"Hey {first_name}," if first_name else "Hey,"
    ref = f"for {brand}" if brand else "for your product"
    return (
        f"{greet} keeping this super brief — we run SoftUGC, an owned short-form AI UGC network "
        f"(183.5M organic views in 90 days across TikTok/Reels/Shorts, zero physical shoots, 13-40x cheaper than clippers). "
        f"Happy to drop 3 custom demo reels {ref} if you want to test a fresh acquisition angle."
    )


def _call_claude_messages(prompt_text: str, *, system_text: str, timeout: float = 30.0) -> str:
    kie_key = (os.getenv("KIE_API_KEY") or "").strip()
    if kie_key:
        resp = requests.post(
            os.getenv("KIE_CLAUDE_URL", "https://api.kie.ai/claude/v1/messages"),
            headers={
                "Authorization": f"Bearer {kie_key}",
                "x-api-key": kie_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={
                "model": os.getenv("CLAUDE_COPY_MODEL", "claude-sonnet-5-5"),
                "max_tokens": 350,
                "system": system_text,
                "messages": [{"role": "user", "content": prompt_text}],
            },
            timeout=float(timeout),
        )
        resp.raise_for_status()
        data = resp.json()
        blocks = data.get("content") or []
        if isinstance(blocks, list) and blocks and isinstance(blocks[0], Mapping):
            txt = str(blocks[0].get("text") or "").strip()
            if txt:
                return txt
        choices = data.get("choices") or []
        if isinstance(choices, list) and choices:
            return str((choices[0].get("message") or {}).get("content") or "").strip()

    api_key, base_url = relay_endpoint()
    if not api_key:
        raise RuntimeError("Neither KIE_API_KEY nor RELAYFAST_API_KEY/LLM_API_KEY is set for Claude personalization")
    last_exc: Exception | None = None
    for mdl in ("claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6"):
        try:
            resp = requests.post(
                completions_url(mdl, base_url),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": mdl,
                    "max_tokens": 350,
                    "temperature": 0.4,
                    "messages": [
                        {"role": "system", "content": system_text},
                        {"role": "user", "content": prompt_text},
                    ],
                },
                timeout=float(timeout),
            )
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], Mapping):
                txt = str((choices[0].get("message") or {}).get("content") or "").strip()
                if txt:
                    return txt
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Claude completion returned empty text")


def generate_super_personal_dm_claude(
    row: Mapping[str, Any],
    *,
    site_desc: str = "",
    llm_fn: Callable[[str, str], str] | None = None,
) -> str:
    """Generate a hyper-personalized 2-3 sentence SoftUGC Telegram DM via Claude only."""
    lang = "ru" if str(row.get("lang") or "").lower() == "ru" else "en"
    system_prompt = (
        "You write sharp, natural, 2-3 sentence Telegram re-engagement DMs on behalf of SoftUGC "
        "(AI short-form UGC on an owned TikTok/Reels/Shorts network: 183.5M views in 90 days, "
        "1,500+ reels/mo, zero shoots, 13-40x cheaper than standard clippers). "
        "Rules: "
        "1) Reference the founder's concrete product/brand/niche/site angle naturally without sounding creepy or robotic. "
        "2) NEVER mention any legacy/old agency name, OFM, OnlyFans, or generic clichés. "
        "3) Include the brand name SoftUGC once. "
        "4) Write strictly in the requested language (" + ("Russian" if lang == "ru" else "English") + "). "
        "5) End with a low-friction offer to send 3 tailored demo reels. Return ONLY the DM text."
    )
    payload = {
        "language": lang,
        "name": str(row.get("name") or "")[:80],
        "company": str(row.get("company") or row.get("project") or "")[:100],
        "niche": str(row.get("niche") or "")[:80],
        "url": str(row.get("url") or row.get("project_url") or "")[:180],
        "site_summary": str(site_desc or "")[:280],
        "crm_note": str(row.get("note") or "")[:320],
        "reengage_bucket": str(row.get("reengage_bucket") or ""),
    }
    user_prompt = json.dumps(payload, ensure_ascii=False)
    try:
        raw = llm_fn(user_prompt, system_prompt) if llm_fn is not None else _call_claude_messages(user_prompt, system_text=system_prompt)
        cleaned = str(raw or "").strip().strip('"').strip()
        if cleaned and not _FORBIDDEN_COPY_RE.search(cleaned) and "softugc" in cleaned.lower():
            return cleaned
    except Exception as exc:
        print(f"[reengage_super_personal] Claude fallback for @{row.get('username')}: {exc}", file=sys.stderr)
    return _fallback_personal_dm(row, lang=lang)


def enrich_and_personalize_finalists(
    finalists: Sequence[Mapping[str, Any]],
    *,
    fetch_sites: bool = True,
    llm_fn: Callable[[str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch live homepage context and attach Claude-authored `step1_text` for each finalist."""
    items = [dict(r) for r in finalists]
    site_map: dict[str, str] = {}
    if fetch_sites:
        urls = list({str(r.get("url") or r.get("project_url") or "").strip() for r in items if str(r.get("url") or r.get("project_url") or "").startswith(("http://", "https://"))})
        if urls:
            with ThreadPoolExecutor(max_workers=min(8, len(urls))) as pool:
                for u, prof in zip(urls, pool.map(fetch_site_profile, urls)):
                    site_map[u] = str((prof or {}).get("desc") or "").strip()

    for r in items:
        u = str(r.get("url") or r.get("project_url") or "").strip()
        sdesc = site_map.get(u, "")
        r["site_desc"] = sdesc
        r["step1_text"] = generate_super_personal_dm_claude(r, site_desc=sdesc, llm_fn=llm_fn)
    return items


def stage_paused_reengage_campaigns(conn, finalists: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Enroll personalized finalists into PAUSED RU/EN campaigns and run Rule 5 preview."""
    by_lang: dict[str, list[dict[str, Any]]] = {"en": [], "ru": []}
    for r in finalists:
        lang = "ru" if str(r.get("lang") or "").lower() == "ru" else "en"
        by_lang[lang].append(dict(r))

    existing_camps = {str(c.get("name") or ""): c for c in list_campaigns(conn, include_recipients=False)}
    now = utc_now()
    results: dict[str, Any] = {}

    for lang, rows in by_lang.items():
        if not rows:
            continue
        cname = REENGAGE_CAMPAIGN_RU if lang == "ru" else REENGAGE_CAMPAIGN_EN
        camp = existing_camps.get(cname)
        if camp is None:
            camp = create_campaign(
                conn,
                name=cname,
                daily_limit=15,
                steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
                status="paused",
                segment="whale",
                language=lang,
                copy_profile="default",
            )
        cid = int(camp["id"])
        # Always enforce paused state on re-engagement campaigns until human approves preview.
        conn.execute(
            "UPDATE campaigns SET status = 'paused', updated_at = ? WHERE id = ?",
            (now, cid),
        )
        existing_rec = conn.execute(
            "SELECT lead_id, username FROM campaign_recipients WHERE campaign_id = ?",
            (cid,),
        ).fetchall()
        seen_lids = {int(x["lead_id"]) for x in existing_rec if x["lead_id"]}
        seen_unames = {str(x["username"]).strip().lstrip("@").lower() for x in existing_rec if x["username"]}

        inserted = 0
        for row in rows:
            lid = int(row["lead_id"])
            uname = str(row.get("username") or "").strip().lstrip("@")
            if lid in seen_lids or uname.lower() in seen_unames:
                continue
            tg_id = row.get("telegram_user_id")
            if tg_id is None:
                tg_id = 900000 + lid
            conn.execute(
                """
                INSERT INTO campaign_recipients (
                    campaign_id, lead_id, telegram_user_id, username, name,
                    company, note, website, category, step1_text,
                    current_step, status, last_sent_at, error_text, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'pending', NULL, NULL, ?, ?)
                """,
                (
                    cid,
                    lid,
                    int(tg_id),
                    uname,
                    str(row.get("name") or uname),
                    str(row.get("company") or row.get("project") or "") or None,
                    str(row.get("note") or "") or None,
                    str(row.get("url") or row.get("project_url") or "") or None,
                    str(row.get("niche") or row.get("category") or "") or None,
                    str(row.get("step1_text") or ""),
                    now,
                    now,
                ),
            )
            seen_lids.add(lid)
            seen_unames.add(uname.lower())
            inserted += 1
        conn.commit()
        preview = preview_outreach_batch(conn, cid)
        results[lang] = {
            "campaign_id": cid,
            "campaign_name": cname,
            "status": "paused",
            "inserted": inserted,
            "preview_ok": bool(preview.get("ok")),
            "forbidden_pattern_count": int(preview.get("forbidden_pattern_count") or 0),
        }
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Super-personalized B2C re-engagement pipeline")
    mode_grp = ap.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", default=True, help="Preview finalists without writing CRM (default)")
    mode_grp.add_argument("--apply", action="store_true", help="Stage PAUSED campaigns + recipients in CRM DB")
    ap.add_argument("--unread-only", action="store_true")
    ap.add_argument("--include-campaign-5", action="store_true")
    ap.add_argument("--top-pct", type=float, default=15.0)
    ap.add_argument("--min-tier", type=float, default=2.5)
    ap.add_argument("--max-finalists", type=int, default=80)
    ap.add_argument("--no-decision2", action="store_true")
    ap.add_argument("--no-site-fetch", action="store_true")
    ap.add_argument("--output", default="data/leadgen_state/reengage_super_personal_preview.jsonl")
    args = ap.parse_args(argv)

    conn = connect()
    candidates = load_norepliable_tg_leads(
        conn,
        include_campaign_5=bool(args.include_campaign_5),
        unread_only=bool(args.unread_only),
    )
    finalists, stats = select_and_rank_reengage_finalists(
        candidates,
        use_decision2=(not args.no_decision2),
        min_tier=float(args.min_tier),
        top_pct=float(args.top_pct),
        max_finalists=int(args.max_finalists),
    )
    enriched = enrich_and_personalize_finalists(finalists, fetch_sites=(not args.no_site_fetch))

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    tmp_out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in enriched) + ("\n" if enriched else ""),
        encoding="utf-8",
    )
    tmp_out.replace(out_path)

    staged = stage_paused_reengage_campaigns(conn, enriched) if args.apply else None
    ru_samples = [r for r in enriched if r.get("lang") == "ru"][:5]
    en_samples = [r for r in enriched if r.get("lang") == "en"][:5]
    summary = {
        "mode": "apply" if args.apply else "dry_run",
        "stats": stats,
        "ru_finalists": sum(1 for r in enriched if r.get("lang") == "ru"),
        "en_finalists": sum(1 for r in enriched if r.get("lang") == "en"),
        "output": str(out_path),
        "staged": staged,
        "ru_samples": [{"username": r["username"], "company": r["company"], "step1_text": r["step1_text"]} for r in ru_samples],
        "en_samples": [{"username": r["username"], "company": r["company"], "step1_text": r["step1_text"]} for r in en_samples],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
