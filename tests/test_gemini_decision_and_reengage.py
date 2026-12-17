from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import sys
import time

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from app.db import connect, init_db, utc_now
from app.leads import create_lead
from app.outreach import create_campaign
from leadgen import (
    b2c_group_bandit,
    gemini_decision,
    reengage_b2c_super_personal,
    tg_b2c_audit,
    tg_llm_qualify,
)


def _mock_decision_response(
    *,
    is_b2c: float,
    anti_icp: float,
    category: str,
    tier: float,
    tokens: int = 120,
):
    return SimpleNamespace(
        status_code=200,
        text="{}",
        json=lambda: {
            "answers": {
                "is_b2c_decision_maker": {"type": "noul", "noul": is_b2c, "confidence": is_b2c},
                "is_anti_icp_leak": {"type": "noul", "noul": anti_icp, "confidence": 1.0 - anti_icp},
                "b2c_category": {"type": "choice", "choice": category, "confidence": 0.91},
                "icp_tier": {"type": "score", "score": tier, "confidence": 0.88},
            },
            "usage": {"total_input_tokens": tokens, "total_output_tokens": 0},
        },
    )


def test_gemini_decision2_rest_payload_thresholds_and_fail_open() -> None:
    captured: list[dict] = []

    def _fake_post(url, *, headers=None, json=None, timeout=15.0):
        captured.append({"url": url, "headers": headers, "json": json})
        inp = (json or {}).get("input") or ""
        if "smm_agency" in inp:
            return _mock_decision_response(is_b2c=0.12, anti_icp=0.92, category="non_b2c", tier=0.2)
        if "api_err" in inp:
            return SimpleNamespace(status_code=500, text="upstream busy", json=lambda: {})
        return _mock_decision_response(is_b2c=0.91, anti_icp=0.05, category="saas_ai_app", tier=3.8, tokens=140)

    kept, dropped, stats = gemini_decision.filter_b2c_leads_batch(
        [
            {"username": "ios_founder", "name": "Timur", "bio": "Co-founder Gymtone.ai fitness app"},
            {"username": "smm_agency", "name": "Max", "bio": "We run an SMM agency for local businesses"},
            {"username": "api_err_user", "name": "Kate", "bio": "Founder skincare brand"},
        ],
        mode="sieve",
        api_key="AIza_test_key",
        http_post=_fake_post,
    )
    assert len(captured) == 3
    assert captured[0]["url"] == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert captured[0]["headers"]["x-goog-api-key"] == "AIza_test_key"
    assert captured[0]["json"]["model"] == "gemini-decision-2"
    assert [r["username"] for r in kept] == ["ios_founder", "api_err_user"]
    assert [r["username"] for r in dropped] == ["smm_agency"]
    assert stats["degraded"] == 1
    assert stats["input_tokens"] == 260
    assert kept[0]["decision2_tier"] == 3.8

    # Chat decision test
    chat_ok = gemini_decision.score_b2c_chat_decision(
        "ios_makers",
        "iOS Makers",
        "App Store consumer app builders",
        api_key="AIza_test_key",
        http_post=lambda u, **kw: SimpleNamespace(
            status_code=200,
            text="{}",
            json=lambda: {
                "answers": {
                    "is_b2c_founder_chat": {"type": "noul", "noul": 0.87},
                    "is_spam_b2b_or_ofm_chat": {"type": "noul", "noul": 0.08},
                }
            },
        ),
    )
    assert chat_ok["ok"] is True and chat_ok["pass_chat"] is True


def test_tg_llm_qualify_prefilters_noise_before_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"username": "app_whale", "name": "Dmitrii Polushin", "bio": "Co-founder along.ae iOS consumer app", "project_url": "https://along.ae", "has_monetization_signal": True},
        {"username": "noisy_trader", "name": "Joe", "bio": "Forex student asking MT5 questions"},
    ]

    monkeypatch.setenv("GEMINI_API_KEY", "AIza_test_key")
    monkeypatch.setenv("RELAYFAST_API_KEY", "rf_test_key")
    monkeypatch.setenv("GEMINI_DECISION_PREFILTER", "1")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(tg_llm_qualify, "_is_d2_configured", lambda: True)
    monkeypatch.setattr(tg_llm_qualify, "_run_typesafe_safely", lambda rs: [None] * len(rs))
    monkeypatch.setattr(tg_llm_qualify, "chain", lambda: ["claude-sonnet-5-5"])
    monkeypatch.setattr(tg_llm_qualify, "relay_endpoint", lambda: ("rf_test_key", "https://example.invalid"))

    def _mock_d2_batch(items, mode="sieve"):
        kept, drop = [], []
        for r in items:
            rc = dict(r)
            if r["username"] == "app_whale":
                rc.update({"decision2_b2c_prob": 0.92, "decision2_anti_icp_prob": 0.04, "decision2_tier": 3.7})
                kept.append(rc)
            else:
                rc.update({"decision2_b2c_prob": 0.09, "decision2_anti_icp_prob": 0.89, "decision2_tier": 0.1})
                drop.append(rc)
        return kept, drop, {"evaluated": len(items), "kept": 1, "dropped": 1, "degraded": 0, "input_tokens": 200}

    monkeypatch.setattr(tg_llm_qualify, "_d2_filter_b2c_leads_batch", _mock_d2_batch)

    claude_seen: list[str] = []

    def _fake_claude_retry(batch, *, deadline_mono=None):
        claude_seen.extend(r["username"] for r in batch)
        return [
            {
                "is_lead": True,
                "icp_score": 88,
                "monetization": "iap",
                "short_form_fit": True,
                "category": "SaaS / AI app",
                "role": "Founder",
                "project": "Along.ae",
                "project_url": "https://along.ae",
                "what_they_do": "Consumer iOS apps",
            }
            for _ in batch
        ]

    monkeypatch.setattr(tg_llm_qualify, "call_llm_retry", _fake_claude_retry)

    quarantine_rows: list[dict] = []
    kept_out, dropped_cnt = tg_llm_qualify.qualify_loaded(
        rows,
        batch_size=10,
        quarantine_out=quarantine_rows,
        quarantine_dir=str(tmp_path),
    )
    assert [r["username"] for r in kept_out] == ["app_whale"]
    assert claude_seen == ["app_whale"]  # noisy_trader never even touched Claude!
    assert dropped_cnt >= 1
    assert any("gemini_decision2_sieve" in str(q.get("drop_reason") or q.get("reason") or q) for q in quarantine_rows)
    assert "gemini_decision2_sieve" in (tmp_path / "quarantined_unqualified.jsonl").read_text(encoding="utf-8")


def test_tg_b2c_audit_uses_decision2_when_key_set_and_falls_back_when_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cands = [
        {"username": "fit_app", "name": "Timur", "bio": "Co-founder Gymtone.ai fitness AI app"},
        {"username": "b2b_bot", "name": "Denis", "bio": "WhatsApp API integration for enterprise banks"},
    ]

    # 1. With GEMINI_API_KEY configured
    monkeypatch.setattr(tg_b2c_audit, "_is_d2_configured", lambda: True)
    monkeypatch.setattr(
        tg_b2c_audit,
        "_d2_filter_b2c_leads_batch",
        lambda rows, mode="audit": (
            [{**rows[0], "decision2_b2c_prob": 0.90, "decision2_anti_icp_prob": 0.05, "decision2_tier": 3.5}],
            [{**rows[1], "decision2_b2c_prob": 0.14, "decision2_anti_icp_prob": 0.85, "decision2_tier": 0.4}],
            {"evaluated": 2, "kept": 1, "dropped": 1, "degraded": 0, "input_tokens": 180},
        ),
    )
    app1, rej1 = tg_b2c_audit.audit_b2c_candidates(cands, use_llm=True)
    assert [r["username"] for r in app1] == ["fit_app"]
    assert app1[0]["audit_status"] == "approved_decision2"
    assert [r["username"] for r in rej1] == ["b2b_bot"]

    # 2. When GEMINI_API_KEY unset -> falls back cleanly to Relay Fast / caller
    monkeypatch.setattr(tg_b2c_audit, "_is_d2_configured", lambda: False)
    app2, rej2 = tg_b2c_audit.audit_b2c_candidates(
        cands,
        use_llm=True,
        llm_caller=lambda chunk: [{"approve": True, "confidence": 85, "reason": "ok"} for _ in chunk],
    )
    assert len(app2) == 2 and len(rej2) == 0


def test_bandit_uses_decision2_chat_filter_when_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(b2c_group_bandit, "_is_d2_configured", lambda: True)
    monkeypatch.setattr(
        b2c_group_bandit,
        "_score_b2c_chat_decision",
        lambda h, t, a, p: {"ok": True, "pass_chat": (h == "good_b2c_chat"), "is_b2c_prob": 0.9, "anti_prob": 0.05},
    )
    promoted = b2c_group_bandit.promote_discovered_b2c_chats(
        tmp_path,
        candidates=[
            {"username": "good_b2c_chat", "title": "Consumer AI Apps Founders", "participants_count": 1200},
            {"username": "bad_crypto_noise", "title": "App founders & AI Builders", "participants_count": 1200},
        ],
    )
    assert promoted == ["good_b2c_chat"]


def test_super_personal_reengage_extracts_ranks_personalizes_and_stages_paused(tmp_path: Path) -> None:
    db_path = tmp_path / "crm.db"
    conn = connect(db_path)
    init_db(conn)
    now = utc_now()

    l_unread_en = create_lead(
        conn,
        name="Adam Pivko",
        username="apivko_demo",
        company="DirectMeds",
        niche="E-com / D2C",
        url="https://directmeds.com",
        note="CMO @ DirectMeds telehealth weight-loss brand",
        status="waiting",
    )["id"]
    l_untouched_ru = create_lead(
        conn,
        name="Дмитрий Полушин",
        username="dmitrii_demo",
        company="Along.ae",
        niche="SaaS / AI app",
        url="https://along.ae",
        note="Co-founder along.ae | iOS apps",
        status="new",
    )["id"]
    l_replied = create_lead(conn, name="Replied", username="replied_u", company="FitApp", niche="SaaS / AI app", status="talking")["id"]
    l_won = create_lead(conn, name="Won", username="won_u", company="SkinBrand", niche="E-com / D2C", status="won")["id"]
    l_ofm = create_lead(conn, name="OFM", username="ofm_u", company="ModelAgency", niche="OFM / AI UGC", status="new")["id"]

    old_camp = create_campaign(conn, name="Old Outreach EN", daily_limit=20, status="paused", language="en")
    old_cid = int(old_camp["id"])
    # Sent Step 1 to l_unread_en (no read dialog -> unread_no_reply), and replied on l_replied
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, telegram_user_id, username, name, current_step, status, last_sent_at, created_at, updated_at)
        VALUES (?, ?, 1001, 'apivko_demo', 'Adam Pivko', 1, 'completed', ?, ?, ?)
        """,
        (old_cid, l_unread_en, now, now, now),
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, telegram_user_id, username, name, current_step, status, last_sent_at, created_at, updated_at)
        VALUES (?, ?, 1002, 'replied_u', 'Replied', 1, 'replied', ?, ?, ?)
        """,
        (old_cid, l_replied, now, now, now),
    )
    conn.commit()

    cands = reengage_b2c_super_personal.load_norepliable_tg_leads(conn, unread_only=False)
    cand_map = {c["username"]: c for c in cands}
    assert set(cand_map.keys()) == {"apivko_demo", "dmitrii_demo"}
    assert cand_map["apivko_demo"]["reengage_bucket"] == "unread_no_reply"
    assert cand_map["dmitrii_demo"]["reengage_bucket"] == "never_contacted"
    assert cand_map["apivko_demo"]["lang"] == "en"
    assert cand_map["dmitrii_demo"]["lang"] == "ru"

    # Inject pre-computed Decision 2 tiers and test ranking + top_pct slicing
    cand_map["apivko_demo"].update({"decision2_tier": 3.9, "decision2_b2c_prob": 0.94})
    cand_map["dmitrii_demo"].update({"decision2_tier": 3.7, "decision2_b2c_prob": 0.90})
    finalists, stats = reengage_b2c_super_personal.select_and_rank_reengage_finalists(
        list(cand_map.values()),
        use_decision2=False,
        min_tier=2.5,
        top_pct=100,
        max_finalists=10,
    )
    assert [f["username"] for f in finalists] == ["apivko_demo", "dmitrii_demo"]

    personalized = reengage_b2c_super_personal.enrich_and_personalize_finalists(
        finalists,
        fetch_sites=False,
        llm_fn=lambda user_json, sys_txt: (
            "Привет, Дмитрий! Посмотрели Along.ae для iOS. Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, гарантируем от 2M просмотров в месяц без съёмок и продакшена: вы платите за реальные просмотры, а не за ролики. Готовы протестировать это как дополнительный канал привлечения?"
            if '"language": "ru"' in user_json
            else "Hey Adam, DirectMeds runs paid growth in telehealth weight loss. SoftUGC can layer 2M+ guaranteed Tier-1 organic views per month on top of your existing funnel across our owned TikTok, Reels and Shorts network without shoots: you pay for views, not videos. Would you be open to testing this as an extra acquisition layer?"
        ),
    )
    assert len(personalized) == 2
    assert all("creatoros" not in p["step1_text"].lower() for p in personalized)
    assert all("183.5m" not in p["step1_text"].lower() for p in personalized)
    assert all(p.get("step2_text") and p.get("step3_text") for p in personalized)
    assert all(p.get("personalization_source") == "llm" for p in personalized)

    staged = reengage_b2c_super_personal.stage_paused_reengage_campaigns(conn, personalized)
    assert staged["en"]["status"] == "paused"
    assert staged["ru"]["status"] == "paused"
    assert staged["en"]["copy_profile"] == "softugc_v3"
    assert staged["ru"]["copy_profile"] == "softugc_v3_ru"
    assert staged["en"]["inserted"] == 1
    assert staged["ru"]["inserted"] == 1
    assert staged["en"]["preview_ok"] is True
    assert staged["ru"]["preview_ok"] is True
    assert staged["en"]["forbidden_pattern_count"] == 0
    assert staged["ru"]["forbidden_pattern_count"] == 0


def test_reengage_language_name_guard_and_tg_online_site_enrichment() -> None:
    # 1. Russian internal CRM note ("Наш угол: ...") MUST NOT turn an EN founder into RU!
    en_lead = {
        "name": "Sarah Lee",
        "username": "xsarahleee",
        "company": "Glow Recipe",
        "niche": "E-com / D2C",
        "url": "https://glowrecipe.com",
        "site_html_lang": "en-US",
        "site_desc": "Clinically effective clean skincare",
        "note": "Co-CEO, Co-Founder at Glow Recipe\nНаш угол: Привет, мы делаем AI UGC...",
    }
    assert reengage_b2c_super_personal.strip_internal_crm_annotations(en_lead["note"]) == "Co-CEO, Co-Founder at Glow Recipe"
    assert reengage_b2c_super_personal.detect_reengage_language(en_lead) == "en"
    assert reengage_b2c_super_personal.resolve_verified_first_name(en_lead) == "Sarah"

    # RU lead detected via live TG Cyrillic bio even if site is English .ae
    ru_lead = {
        "name": "Dmitrii",
        "username": "dmitrii_u",
        "company": "Along.ae",
        "url": "https://along.ae",
        "tg_first_name": "Дмитрий",
        "tg_bio": "Делаю iOS приложения",
    }
    assert reengage_b2c_super_personal.detect_reengage_language(ru_lead) == "ru"
    assert reengage_b2c_super_personal.resolve_verified_first_name(ru_lead) == "Дмитрий"

    # Non-human / brand / generic names rejected to "" so greeting stays neutral
    assert reengage_b2c_super_personal.resolve_verified_first_name({"name": "SQUATWOLF Official", "company": "SQUATWOLF", "username": "squatwolf"}) == ""
    assert reengage_b2c_super_personal.resolve_verified_first_name({"name": "apivko_123", "username": "apivko_123"}) == ""

    # 2. Deterministic greeting/name guard catches wrong names and hallucinated names
    fixed_wrong = reengage_b2c_super_personal._enforce_greeting_name_guard(
        "Hey Avi, noticed Bright Money scales on TikTok. SoftUGC helps.",
        "Petko",
        lang="en",
        company="Bright Money",
    )
    assert fixed_wrong.startswith("Hey Petko,")
    fixed_none = reengage_b2c_super_personal._enforce_greeting_name_guard(
        "Привет, Avi! Видел ваш бренд Bright Money. SoftUGC крутит AI-рилсы.",
        "",
        lang="ru",
        company="Bright Money",
    )
    assert fixed_none.startswith("Здравствуйте!") and "Avi" not in fixed_none
    preserved_same = reengage_b2c_super_personal._enforce_greeting_name_guard(
        "Сара, привет! Glow Recipe делает крутую косметику. SoftUGC помогает.",
        "Sarah",
        lang="ru",
        company="Glow Recipe",
    )
    assert preserved_same.startswith("Сара, привет!")

    # 3. Live TG online filter + pure agency site reject
    now_ts = time.time()
    cands = [
        {"lead_id": 1, "username": "active_founder", "name": "Petko Plachkov", "company": "Bright Money", "url": "https://brightmoney.co", "note": "Co-Founder\nНаш угол: тест"},
        {"lead_id": 2, "username": "stale_founder", "name": "Old Lead", "company": "AppX", "url": "https://appx.io", "note": "Founder"},
        {"lead_id": 3, "username": "agency_lead", "name": "Agency Boss", "company": "ScaleStudio", "url": "https://scalestudio.io", "note": "Marketing"},
        {"lead_id": 4, "username": "dead_user", "name": "Gone", "company": "Zero", "note": "Founder"},
    ]

    def _fake_tg_enricher(rows):
        out = []
        for r in rows:
            rc = dict(r)
            u = rc["username"]
            if u == "active_founder":
                rc.update({"tg_lookup_status": "ok", "tg_first_name": "Petko", "tg_last_seen_bucket": "recently", "tg_bio": "Building Bright Money consumer fintech"})
            elif u == "stale_founder":
                rc.update({"tg_lookup_status": "ok", "tg_first_name": "Old", "tg_last_seen_bucket": "offline", "tg_was_online_ts": now_ts - 20 * 86400})
            elif u == "agency_lead":
                rc.update({"tg_lookup_status": "ok", "tg_first_name": "Agency", "tg_last_seen_bucket": "online"})
            else:
                rc.update({"tg_lookup_status": "not_found"})
            out.append(rc)
        return out

    tg_kept, tg_st = reengage_b2c_super_personal.enrich_candidates_telegram_live(
        cands,
        require_online=True,
        max_online_days=7,
        tg_enricher=_fake_tg_enricher,
    )
    assert [r["username"] for r in tg_kept] == ["active_founder", "agency_lead"]
    assert tg_st["tg_dropped_dead_or_bot"] == 1
    assert tg_st["tg_dropped_inactive"] == 1

    site_kept, site_st = reengage_b2c_super_personal.enrich_candidates_sites_batch(
        tg_kept,
        fetch_sites=True,
        site_fetcher=lambda u: (
            {"site_fetched": True, "site_html_lang": "en", "site_desc": "All-in-one money app", "has_monetization_signal": True, "has_agency_signal": False, "has_app_store": True, "has_play_store": True}
            if "brightmoney" in u
            else {"site_fetched": True, "site_html_lang": "en", "site_desc": "Marketing agency book a discovery call", "has_monetization_signal": False, "has_agency_signal": True, "has_app_store": False, "has_play_store": False}
        ),
    )
    assert [r["username"] for r in site_kept] == ["active_founder"]
    assert site_st["agency_rejected"] == 1
    assert site_kept[0]["lang"] == "en"
    assert site_kept[0]["verified_first_name"] == "Petko"


def test_parse_status_text_tme_web_and_crm_live_profile_enrichment(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    ref_now = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
    assert reengage_b2c_super_personal.parse_status_text_active_within_days("В сети", 7, now_utc=ref_now) == ("online", True)
    assert reengage_b2c_super_personal.parse_status_text_active_within_days("Был(а) недавно", 7, now_utc=ref_now) == ("recently", True)
    assert reengage_b2c_super_personal.parse_status_text_active_within_days("Был(а) на этой неделе", 7, now_utc=ref_now) == ("last_week", True)
    assert reengage_b2c_super_personal.parse_status_text_active_within_days("Был(а) в этом месяце", 7, now_utc=ref_now) == ("last_month", False)
    assert reengage_b2c_super_personal.parse_status_text_active_within_days("Был(а) 14.12 12:00 UTC", 7, now_utc=ref_now) == ("offline", True)
    assert reengage_b2c_super_personal.parse_status_text_active_within_days("Был(а) 01.12 12:00 UTC", 7, now_utc=ref_now) == ("offline", False)
    assert reengage_b2c_super_personal.parse_status_text_active_within_days(None, 7, now_utc=ref_now) == ("empty", False)

    tme_cands = [
        {"lead_id": 1, "telegram_user_id": 1001, "username": "rasta_selecta", "name": "Geo", "note": "Наш угол: тест"},
        {"lead_id": 2, "telegram_user_id": 1002, "username": "some_bot", "name": "Bot", "note": ""},
        {"lead_id": 3, "telegram_user_id": 1003, "username": "missing_with_uid", "name": "Alex", "note": "Founder"},
        {"lead_id": 4, "telegram_user_id": None, "username": "missing_no_uid", "name": "Ghost", "note": ""},
    ]
    tme_res, tme_st = reengage_b2c_super_personal.enrich_candidates_tme_web(
        tme_cands,
        probe_fn=lambda u: (
            {"kind": "user", "title": "George Basiladze", "bio": "Founder https://wert.io"}
            if u == "rasta_selecta"
            else ({"kind": "bot", "title": "HelperBot", "bio": ""} if u == "some_bot" else {"kind": "missing", "title": "", "bio": ""})
        ),
    )
    assert [r["username"] for r in tme_res] == ["rasta_selecta", "missing_with_uid"]
    assert tme_res[0]["url"] == "https://wert.io"
    assert tme_res[0]["tg_first_name"] == "George"
    assert tme_res[0]["tme_bio"] == "Founder https://wert.io"
    assert tme_st["tme_dropped_bot_or_channel"] == 1
    assert tme_st["tme_dropped_dead"] == 1
    assert tme_st["tme_missing_kept_with_uid"] == 1

    # Layer 3 live CRM profile check filters stale/scam/missing-non-live while keeping online users
    crm_in = [
        dict(tme_res[0], company="Wert.io"),
        dict(tme_res[1], company="RealBrand"),
        {"lead_id": 5, "telegram_user_id": 1005, "username": "stale_user", "name": "Ivan", "note": "Наш угол: тест"},
        {"lead_id": 6, "telegram_user_id": 1006, "username": "null_status", "name": "Joe", "note": ""},
        {"lead_id": 7, "telegram_user_id": 1007, "username": "scam_user", "name": "Scam", "note": ""},
    ]

    def _fake_profile_fetcher(row):
        u = row["username"]
        if u == "rasta_selecta":
            return {"source": "telegram_live", "first_name": "George", "last_name": "Basiladze", "status_text": "В сети", "bio": "Founder @ Wert"}
        if u == "missing_with_uid":
            return {"source": "telegram_live", "first_name": "Алексей", "status_text": "Был(а) недавно", "bio": "Строю AI продукт"}
        if u == "stale_user":
            return {"source": "telegram_live", "first_name": "Ivan", "status_text": "Был(а) в этом месяце"}
        if u == "scam_user":
            return {"source": "telegram_live", "first_name": "Scam", "status_text": "В сети", "is_scam": True}
        return {"source": "telegram_live", "first_name": "Joe", "status_text": None}

    crm_kept, crm_st = reengage_b2c_super_personal.enrich_candidates_crm_live_profile(
        crm_in,
        require_online=True,
        max_online_days=7,
        profile_fetcher=_fake_profile_fetcher,
    )
    assert [r["username"] for r in crm_kept] == ["rasta_selecta", "missing_with_uid"]
    assert crm_kept[0]["lang"] == "en"
    assert crm_kept[1]["lang"] == "ru"
    assert crm_kept[1]["verified_first_name"] == "Алексей"
    assert crm_st["crm_profile_dropped_scam_or_dead"] == 1
    assert crm_st["crm_profile_dropped_inactive"] == 2

    # 4. SoftUGC v3 completeness check, retry on truncated output, and Ilia <-> Илья translit match
    assert reengage_b2c_super_personal._is_complete_dm("Hey Tyler, with AI-made reels and z") is False
    assert reengage_b2c_super_personal._is_complete_dm(
        "Hey Tyler, SoftUGC can layer 2M+ guaranteed Tier-1 organic views per month on top of your existing funnel across our owned TikTok, Reels and Shorts network: you pay for views, not videos. Would you be open to testing this as an extra acquisition layer?"
    ) is True
    assert reengage_b2c_super_personal._names_match("Ilia", "Илья") is True
    preserved_ilia = reengage_b2c_super_personal._enforce_greeting_name_guard(
        "Илья, привет! В SoftUGC запускаем органический трафик.",
        "Ilia",
        lang="ru",
        company="Higgsfield",
    )
    assert preserved_ilia.startswith("Илья, привет!")

    attempts = []

    def _retry_llm(_u, _s):
        attempts.append(1)
        if len(attempts) == 1:
            return "Hey Tyler, SoftUGC saw Timeline with AI-made reels and z"
        return (
            "Hey Tyler, SoftUGC can add 2M+ guaranteed Tier-1 organic views per month for Timeline across our owned TikTok, Reels and Shorts network without shoots: you pay for views, not videos. "
            "Would you be open to testing this as an extra acquisition layer?"
        )

    retried = reengage_b2c_super_personal.generate_super_personal_dm_claude(
        {"lang": "en", "verified_first_name": "Tyler", "company": "Timeline", "username": "tylersmith"},
        llm_fn=_retry_llm,
    )
    assert len(attempts) == 2 and "extra acquisition layer?" in retried

    # 5. Sniper ICP parity drops Solo Founders & B2B autoposting, and staging refreshes old v2 copy in-place
    solo_row = {
        "lead_id": 9101,
        "username": "solo_rawmind",
        "name": "Raw",
        "company": "Rawmind",
        "niche": "Web3 / Crypto",
        "bio": "TG Group: Solo Founders | RAWMIND.XYZ",
        "note": "TG Group: Solo Founders | RAWMIND.XYZ",
        "url": "https://rawmind.xyz",
    }
    b2b_row = {
        "lead_id": 9102,
        "username": "krylovvk_test",
        "name": "Vasiliy",
        "company": "SMMplanner",
        "niche": "SaaS / AI app",
        "bio": "Сервис автопостинга в соцсети",
        "note": "Сервис автопостинга в соцсети",
        "url": "https://smmplanner.com",
    }
    assert reengage_b2c_super_personal._sniper_violation_for_row(solo_row)
    assert reengage_b2c_super_personal._sniper_violation_for_row(b2b_row)
    kept_icp, icp_st = reengage_b2c_super_personal.select_and_rank_reengage_finalists(
        [solo_row, b2b_row],
        use_decision2=False,
    )
    assert kept_icp == [] and icp_st["deterministic_rejected"] == 2

    db_icp = connect(tmp_path / "icp_purge.db")
    init_db(db_icp)
    l_ok = create_lead(db_icp, name="Melissa Palmer", username="melissa_icp", company="OSEA Malibu", niche="E-com / D2C", url="https://oseamalibu.com", status="waiting")["id"]
    l_bad = create_lead(db_icp, name="Raw", username="solo_rawmind_db", company="Rawmind", niche="Web3 / Crypto", url="https://rawmind.xyz", status="waiting")["id"]
    pc = create_campaign(db_icp, name=reengage_b2c_super_personal.REENGAGE_CAMPAIGN_EN, daily_limit=15, steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}], status="paused", segment="whale", language="en", copy_profile="default")
    now_s = utc_now()
    db_icp.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, telegram_user_id, username, name, company, note, website, category, step1_text, current_step, status, created_at, updated_at)
        VALUES (?, ?, 9911, 'solo_rawmind_db', 'Raw', 'Rawmind', 'TG Group: Solo Founders', 'https://rawmind.xyz', 'Web3 / Crypto', 'Old bad copy', 0, 'pending', ?, ?)
        """,
        (int(pc["id"]), l_bad, now_s, now_s),
    )
    db_icp.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, telegram_user_id, username, name, company, note, website, category, step1_text, current_step, status, created_at, updated_at)
        VALUES (?, ?, 9912, 'melissa_icp', 'Melissa Palmer', 'OSEA Malibu', 'Skincare brand', 'https://oseamalibu.com', 'E-com / D2C', 'Old bad text', 0, 'pending', ?, ?)
        """,
        (int(pc["id"]), l_ok, now_s, now_s),
    )
    db_icp.commit()
    v3_melissa = "Hey Melissa, OSEA Malibu focuses on clean seaweed skincare. SoftUGC can layer 2M+ guaranteed Tier-1 organic views per month on top of your current funnel across our owned TikTok, Reels and Shorts network without shoots: you pay for views, not videos. Would you be open to testing this as an extra acquisition layer?"
    staged_purge = reengage_b2c_super_personal.stage_paused_reengage_campaigns(
        db_icp,
        [{
            "lead_id": l_ok,
            "telegram_user_id": 9912,
            "username": "melissa_icp",
            "name": "Melissa Palmer",
            "verified_first_name": "Melissa",
            "company": "OSEA Malibu",
            "niche": "E-com / D2C",
            "url": "https://oseamalibu.com",
            "lang": "en",
            "bio": "Skincare brand",
            "step1_text": v3_melissa,
            "step2_text": "Bumping this with quick proof for OSEA Malibu.",
            "step3_text": "Closing the loop here for OSEA Malibu.",
            "personalization_source": "llm",
        }],
    )
    assert staged_purge["en"]["purged"] == 1
    assert staged_purge["en"]["updated"] == 1
    assert staged_purge["en"]["inserted"] == 0
    assert staged_purge["en"]["copy_profile"] == "softugc_v3"
    assert staged_purge["en"]["preview_ok"] is True
    assert staged_purge["en"]["forbidden_pattern_count"] == 0
    refreshed_row = db_icp.execute("SELECT step1_text, step2_text, step3_text FROM campaign_recipients WHERE lead_id = ?", (l_ok,)).fetchone()
    assert refreshed_row["step1_text"] == v3_melissa
    assert "OSEA Malibu" in refreshed_row["step2_text"]
