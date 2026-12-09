from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.db import ThreadSafeCursor, as_dict, connect, init_db
from app.funnel_analytics import _recommend_source_weight
from app.leadgen_settings import DEFAULT_FOLLOWER_SEEDS_X_GLOBAL, DEFAULT_LEADGEN_CONFIG
from app.outreach import (
    TG_PHONE_DIRECT_BLOCKED_ERROR,
    _classify_outreach_send_error,
    create_campaign,
    run_autopilot_tick,
    run_campaign_batch,
)
from leadgen import freelance_monitors, job_monitor, tg_scrape_posters, treg_apollo_vein
from leadgen.budget_guard import (
    check_and_reserve_budget,
    check_balances_and_alert,
    get_daily_endpoint_prefix_spend,
    is_provider_paid_allowed,
    record_enrichment_spend,
)
from leadgen.language_router import (
    CAMPAIGN_VACANCY_RU_TG,
    CAMPAIGN_WHALES_RU_TG,
    assert_copy_matches_language,
    route_lead,
)
from app.mcp_server import _campaign_v2_defaults_for_name
from leadgen.outreach_copy import VLAD_STEP2_TEMPLATE, build_outreach_sequence, check_copy_language
from leadgen.vps_autonomous_replenish import (
    _make_budget_callbacks,
    run_autonomous_replenish,
    run_contact_waterfall_with_budget,
)

LEGACY_FORBIDDEN = "Creator" + "OS"


def test_budget_guard_provider_isolation_and_apollo_daily_cap(tmp_path: Path) -> None:
    db_path = tmp_path / "budget_iso.db"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        state = check_balances_and_alert(
            conn,
            treg_balance_fn=lambda: 0.0001,
            monid_balance_fn=lambda: 6.32,
            notify_fn=lambda _msg: True,
            day="2026-12-09",
        )
        assert state.paid_allowed is False
        assert is_provider_paid_allowed(state, "treg") is False
        assert is_provider_paid_allowed(state, "monid") is True

        ok_monid, reason_monid = check_and_reserve_budget(
            conn, provider="monid", estimated_cost=0.05, day="2026-12-09"
        )
        ok_treg, reason_treg = check_and_reserve_budget(
            conn, provider="treg", estimated_cost=0.05, day="2026-12-09"
        )
        assert (ok_monid, reason_monid) == (True, "ok")
        assert ok_treg is False
        assert "treg=" in reason_treg

        # Prefix spend & $3.50/day Apollo sub-cap in _make_budget_callbacks + treg_apollo_vein
        today_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        record_enrichment_spend(
            conn,
            provider="treg",
            endpoint="apollo.people.bulk_enrich",
            lead_key="lead1",
            cost_usd=3.40,
            hit=True,
            day=today_day,
        )
        assert get_daily_endpoint_prefix_spend(conn, "apollo.", day=today_day) == pytest.approx(3.40)

        healthy_state = check_balances_and_alert(
            conn,
            treg_balance_fn=lambda: 50.0,
            monid_balance_fn=lambda: 10.0,
            notify_fn=lambda _msg: True,
            day=today_day,
        )
        guard_fn, _cost_fn = _make_budget_callbacks(conn, DEFAULT_LEADGEN_CONFIG, healthy_state)
        assert guard_fn("treg", "apollo.companies.search", 0.026) is True
        assert guard_fn("treg", "apollo.people.bulk_enrich", 0.26) is False

        treg_calls: list[str] = []
        res_ap = treg_apollo_vein.collect_treg_apollo_leads(
            output_path=tmp_path / "ap.jsonl",
            seen_path=tmp_path / "ap_seen.json",
            limit=10,
            treg_fn=lambda ep, **_kw: treg_calls.append(ep) or (200, {}, 0.0),
            conn=conn,
            apollo_daily_cap_usd=3.41,
        )
        assert res_ap["skipped_budget"] is True
        assert treg_calls == []


def test_parallel_contact_waterfall_order_and_same_thread_safety(tmp_path: Path) -> None:
    # Intentionally check_same_thread=True to verify worker threads marshal DB calls to owner thread
    with contextlib.closing(sqlite3.connect(tmp_path / "strict_thread.db")) as conn:
        state = check_balances_and_alert(
            conn,
            treg_balance_fn=lambda: 0.0001,
            monid_balance_fn=lambda: 6.32,
            notify_fn=lambda _msg: True,
        )
        rows = [{"id": f"lead_{i}", "company": f"Co{i}", "website": f"https://co{i}.com"} for i in range(6)]
        thread_ids: set[int] = set()
        t_lock = threading.Lock()

        def fake_enrich(item, *, budget_guard_fn=None, cost_record_fn=None, monid_fn=None, treg_fn=None, **_kw):
            with t_lock:
                thread_ids.add(threading.get_ident())
            time.sleep(0.05)
            # treg_fn is a disabled stub; monid_fn passed through
            assert budget_guard_fn(provider="monid", endpoint="monid.lookup", estimated_cost=0.01) is True
            assert budget_guard_fn(provider="treg", endpoint="treg.lookup", estimated_cost=0.01) is False
            cost_record_fn(provider="monid", endpoint="monid.lookup", lead_key=item["id"], cost_usd=0.01, hit=True)
            item["enriched_by"] = "parallel_ok"
            item["treg_result"] = treg_fn("x")
            item["monid_result"] = monid_fn("x")
            return item

        out_rows, _st = run_contact_waterfall_with_budget(
            conn,
            rows,
            budget_state=state,
            enrich_fn=fake_enrich,
            treg_fn=lambda ep: {"called_treg": ep},
            monid_fn=lambda ep: {"called_monid": ep},
            per_lead_timeout_sec=5.0,
        )
        assert [r["id"] for r in out_rows] == [f"lead_{i}" for i in range(6)]
        assert all(r["enriched_by"] == "parallel_ok" for r in out_rows)
        assert all(r["treg_result"] == {} for r in out_rows)
        assert all(r["monid_result"] == {"called_monid": "x"} for r in out_rows)
        assert len(thread_ids) >= 2
        assert get_daily_endpoint_prefix_spend(conn, "monid.") == pytest.approx(0.06)


def test_monid_veins_run_while_treg_at_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "monid_veins.db"
    state_dir = tmp_path / "state"
    sessions_dir = tmp_path / "sessions"
    state_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CRMTG_DB_PATH", str(db_path))
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(tmp_path / "cfg.json"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "")

    conn = connect(db_path)
    init_db(conn)
    create_campaign(conn, name="Whales EN — TG", daily_limit=30, status="running", leadgen_enabled=True)

    monkeypatch.setattr("leadgen.vps_autonomous_replenish.check_monid_ready", lambda: True)
    monkeypatch.setattr("leadgen.vps_autonomous_replenish.check_treg_ready", lambda: True)
    invoked: list[tuple[list[str], dict[str, str]]] = []

    def spy_run(cmd, **kwargs):
        strs = [str(c) for c in cmd]
        invoked.append((strs, dict(kwargs.get("env") or {})))
        if "--output" in strs:
            p = Path(strs[strs.index("--output") + 1])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(subprocess, "run", spy_run)
    try:
        from app.leadgen_settings import save_leadgen_config

        save_leadgen_config(
            conn,
            {
                "enabled": True,
                "b2b": {
                    "enabled": True,
                    "sources": {
                        "high_yield_veins": True,
                        "whop_content_rewards": True,
                        "tiktok_ads": True,
                        "app_stores": True,
                        "social_x_reddit": True,
                        "follower_graph": True,
                        "meta_ads": True,
                        "yc_ph": False,
                        "tma_apps": False,
                        "tg_groups": False,
                    },
                    "limits": {"external_limit": 0},
                },
                "follower_graph": {"enabled": True, "ofm_share_pct": 0},
            },
            sync_cases_file=False,
        )
        res = run_autonomous_replenish(
            conn,
            runner=None,
            budget_treg_balance_fn=lambda: 0.0001,
            budget_monid_balance_fn=lambda: 6.32,
            scraper_sessions_dir=sessions_dir,
            hh_collector_fn=lambda **_kw: {"status": "ok", "rows": []},
            freelance_monitor_fn=lambda **_kw: {"status": "ok", "rows": [], "sources": {}},
        )
        assert res["ok"] is True
        by_script = {Path(c[1]).name: c for c, _e in invoked if len(c) > 1}
        assert "meta_ad_leads.py" not in by_script
        assert "high_yield_veins.py" in by_script
        hy_cmd = by_script["high_yield_veins.py"]
        assert hy_cmd[hy_cmd.index("--veins") + 1] == "whop,tiktok_ads"
        assert "treg_social_leads.py" in by_script
        assert "follower_graph_leads.py" in by_script
        fg_cmd = by_script["follower_graph_leads.py"]
        assert fg_cmd[fg_cmd.index("--ofm-share-pct") + 1] == "0"
        for _cmd, env in invoked:
            assert env.get("BUDGET_PAID_ALLOWED") == "0"
            assert env.get("BUDGET_TREG_ALLOWED") == "0"
            assert env.get("BUDGET_MONID_ALLOWED") == "1"
    finally:
        conn.close()


def test_small_sample_not_quarantined_and_ofm_defaults_zero() -> None:
    w_small, label_small = _recommend_source_weight(
        total_candidates=3,
        contacted=3,
        positive_replies=0,
        calls_booked=0,
        won_count=0,
        won_revenue_usd=0.0,
        rp100_usd=0.0,
        junk_rate_pct=66.7,
        median_positive_rp100=0.0,
        positive_rp100_source_count=0,
    )
    assert (w_small, label_small) == (1.0, "hold")
    w_big, label_big = _recommend_source_weight(
        total_candidates=10,
        contacted=8,
        positive_replies=0,
        calls_booked=0,
        won_count=0,
        won_revenue_usd=0.0,
        rp100_usd=0.0,
        junk_rate_pct=45.0,
        median_positive_rp100=0.0,
        positive_rp100_source_count=0,
    )
    assert (w_big, label_big) == (0.25, "quarantine")
    assert DEFAULT_LEADGEN_CONFIG["follower_graph"]["ofm_share_pct"] == 0
    assert DEFAULT_LEADGEN_CONFIG["b2b"]["sources"]["ofm_groups"] is False
    for competitor in ("arcads", "makeugc", "Creatify_AI", "reelfarm"):
        assert competitor in DEFAULT_FOLLOWER_SEEDS_X_GLOBAL


def test_db_transient_lock_codes_and_outreach_guards(tmp_path: Path) -> None:
    conn = connect(tmp_path / "db_lock_test.db")
    init_db(conn)
    try:
        # Outside tx recovery on SQLITE_BUSY / LOCKED
        cur = conn.cursor()
        assert isinstance(cur, ThreadSafeCursor)
        err5 = sqlite3.OperationalError("database is locked")
        err5.sqlite_errorcode = 5  # type: ignore[attr-defined]
        assert cur._can_recover_busy_snapshot(err5) is True

        # PeerFloodError classification -> account frozen
        assert _classify_outreach_send_error(RuntimeError("PeerFloodError: PEER_FLOOD")) == ("account_dead", "frozen")

        # run_autopilot_tick uses BEGIN IMMEDIATE / transaction cleanly
        res_tick = asyncio.run(run_autopilot_tick(conn, force=False))
        assert res_tick["ok"] is True

        # TG_PHONE_DIRECT_BLOCKED_ERROR writes wa.me link & fallback
        acc_id = int(
            conn.execute(
                "INSERT INTO accounts (phone, session_path, status, created_at, health, provider) VALUES ('+447700900001', 'live.session', 'connected', '2026-12-09T00:00:00', 'active', 'telegram')"
            ).lastrowid
        )
        lead_id = int(
            conn.execute(
                """
                INSERT INTO leads (name, company, phone, niche, note, url, status, segment, language, created_at, updated_at)
                VALUES ('Ali', 'GlowCo', '+971501234567', 'D2C Skincare', 'Scaling consumer reels for GlowCo', 'https://glowco.io', 'new', 'whale', 'en', '2026-12-09T00:00:00', '2026-12-09T00:00:00')
                """
            ).lastrowid
        )
        camp = create_campaign(
            conn,
            name="Whales Lock Test",
            account_ids=[acc_id],
            daily_limit=10,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        rec_id = int(
            conn.execute(
                """
                INSERT INTO campaign_recipients
                (campaign_id, lead_id, name, phone, company, website, category, their_angle, step1_text, current_step, status, created_at, updated_at)
                VALUES (?, ?, 'Ali', '+971501234567', 'GlowCo', 'https://glowco.io', 'D2C Skincare', 'Consumer UGC reels', 'Hey Ali, quick SoftUGC demo reels idea for GlowCo?', 0, 'pending', '2026-12-09T00:00:00', '2026-12-09T00:00:00')
                """,
                (camp["id"], lead_id),
            ).lastrowid
        )
        conn.commit()

        async def _noop_gw(*_a, **_kw):
            return None

        async def _blocked_phone_send(*_a, **_kw):
            raise AssertionError("send_message_by_phone must never be called on workspace accounts")

        fake_gw = SimpleNamespace(
            send_message=_noop_gw,
            send_message_by_phone=_blocked_phone_send,
            get_me=_noop_gw,
        )
        res_b = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=fake_gw, max_send=5))
        assert res_b["sent"] == 0
        rec_after = as_dict(conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (rec_id,)).fetchone())
        assert rec_after["status"] == "failed"
        assert TG_PHONE_DIRECT_BLOCKED_ERROR in (rec_after["error_text"] or "")
        lead_after = as_dict(conn.execute("SELECT manual_action_url FROM leads WHERE id = ?", (lead_id,)).fetchone())
        assert lead_after["manual_action_url"] == "https://wa.me/971501234567"
    finally:
        conn.close()


def test_tg_scrape_posters_3stage_filter_personal_channel_and_days_back(tmp_path: Path) -> None:
    # Stage 1: Hard drop vs commercial override vs marketing agency vs intent listener
    assert tg_scrape_posters.is_hard_dropped_profile("Senior ML Engineer at Google, open to work")[0] is True
    assert tg_scrape_posters.is_hard_dropped_profile("Фрилансер монтажёр, делаю видео на заказ")[0] is True
    assert tg_scrape_posters.is_hard_dropped_profile("Крипто-сигналы, фьючерсы и P2P обмен")[0] is True
    assert tg_scrape_posters.is_hard_dropped_profile("OnlyFans OFM manager")[0] is True
    assert tg_scrape_posters.is_hard_dropped_profile("Senior ML Engineer & Co-Founder building SaaS https://myai.io")[0] is False

    # Agencies allowed as B2B clients (while solo freelancers dropped)
    assert tg_scrape_posters.detect_buyer_type("Founder SEO & Marketing Agency @cmo_pro") == "agency"
    assert tg_scrape_posters.is_match("Founder SEO & Marketing Agency https://cmo.pro", "Marketing") is True

    # Empty bio + buyer intent in message passes
    assert tg_scrape_posters.has_buyer_intent("Ищем подрядчика на UGC рилсы и трафик в TikTok") is True
    assert tg_scrape_posters.is_match("", "Unknown", "Ищем подрядчика на UGC рилсы и трафик в TikTok") is True

    # Empty bio + personal_channel + days_back filtering inside scrape_group
    now_dt = datetime.now(timezone.utc)
    msgs = [
        SimpleNamespace(
            id=11,
            date=now_dt - timedelta(days=5),
            sender_id=5001,
            message="Интересная тема, кто тестил креативы?",
            post=False,
            from_id=None,
            sender=SimpleNamespace(id=5001, username="igor_founder", first_name="Igor", last_name="", bot=False, deleted=False),
        ),
        SimpleNamespace(
            id=12,
            date=now_dt - timedelta(days=45),
            sender_id=5002,
            message="Old message outside 30d window",
            post=False,
            from_id=None,
            sender=SimpleNamespace(id=5002, username="old_user", first_name="Old", last_name="", bot=False, deleted=False),
        ),
    ]

    class FakeClient:
        async def get_entity(self, target):
            if getattr(target, "channel_id", None) == 99001:
                return SimpleNamespace(id=99001, title="Igor SaaS Blog")
            return SimpleNamespace(id=777, title="CMO Chat")

        async def get_messages(self, entity, limit=10):
            if getattr(entity, "id", None) == 99001:
                return [SimpleNamespace(message="Запустили наш сервис аналитики на https://igorapp.ru")]
            return msgs

        async def __call__(self, req):
            if req.__class__.__name__ == "GetFullUserRequest":
                return SimpleNamespace(
                    users=[SimpleNamespace(id=5001, username="igor_founder", first_name="Igor", last_name="", bot=False, deleted=False, verified=False, premium=True)],
                    full_user=SimpleNamespace(about="", personal_chat_id=99001),
                )
            if req.__class__.__name__ == "GetFullChannelRequest":
                return SimpleNamespace(full_chat=SimpleNamespace(about="Строю B2B SaaS для маркетплейсов"))
            raise AssertionError(f"Unexpected call {req}")

    out_path = tmp_path / "pc_test.jsonl"
    with out_path.open("w", encoding="utf-8") as fh:
        rows = asyncio.run(
            tg_scrape_posters.scrape_group(
                FakeClient(),
                "CMO Chat",
                msg_limit=50,
                delay=0.0,
                fh=fh,
                exclude_paths=[],
                mode="posters",
                profile_cache={},
                cursors={},
                days_back=30,
            )
        )
    assert len(rows) == 1
    assert rows[0]["username"] == "igor_founder"
    assert "Строю B2B SaaS" in rows[0]["personal_channel"]
    assert rows[0]["icp_match"] is True


def test_whales_ru_routing_copy_and_job_session_habr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r_ru = route_lead({"name": "Сергей", "company": "РостБренд", "bio": "Основатель SaaS", "source": "tg_groups"}, provider="telegram")
    assert r_ru.target_campaign == CAMPAIGN_WHALES_RU_TG
    assert r_ru.language == "ru"

    r_habr = route_lead({"name": "HR", "company": "BrandRU", "source": "habr_freelance"}, provider="telegram")
    assert r_habr.target_campaign == CAMPAIGN_VACANCY_RU_TG

    seq_ru = build_outreach_sequence(
        {"name": "Алексей", "company": "FlowCRM", "group": "CMO Chat", "their_angle": "B2B CRM"},
        copy_profile="whale_mass_ru",
        language="ru",
    )
    assert "SoftUGC" in seq_ru.step1_text
    assert "CMO Chat" in seq_ru.step1_text
    assert LEGACY_FORBIDDEN.lower() not in seq_ru.step1_text.lower()
    assert "—" not in seq_ru.step1_text and "--" not in seq_ru.step1_text
    assert check_copy_language(seq_ru.step1_text, "ru")[0] is True
    assert assert_copy_matches_language(seq_ru.step1_text, "ru")[0] is True

    seq_ag = build_outreach_sequence(
        {"name": "Сергей", "company": "ArtSEO", "group": "@CMO SEO"},
        copy_profile="agency_whitelabel_ru",
        language="ru",
    )
    assert "white-label" in seq_ag.step1_text.lower()
    assert "—" not in seq_ag.step1_text

    # job_monitor VPS fallback selects existing signals_ro.session if jobs_reader absent
    monkeypatch.delenv("TG_JOBS_SESSION", raising=False)
    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    monkeypatch.setattr(
        job_monitor.os.path,
        "exists",
        lambda p: str(p) == "/opt/crmtg/data/scraper_sessions/signals_ro.session",
    )
    assert job_monitor.resolve_jobs_session_path({}) == "/opt/crmtg/data/scraper_sessions/signals_ro.session"
    assert (
        job_monitor.resolve_jobs_session_path(
            {"vacancies": {"vps_scraper_session": job_monitor.DEFAULT_VPS_JOBS_SESSION}}
        )
        == "/opt/crmtg/data/scraper_sessions/signals_ro.session"
    )

    whales_ru_defaults = _campaign_v2_defaults_for_name(CAMPAIGN_WHALES_RU_TG)
    assert whales_ru_defaults["language"] == "ru"
    assert whales_ru_defaults["copy_profile"] == "whale_mass_ru"
    assert whales_ru_defaults["segment"] == "whale"
    assert all(
        VLAD_STEP2_TEMPLATE not in str(step.get("template_text") or "")
        for step in whales_ru_defaults["steps"]
    )

    # Habr RSS parser
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Нужны AI UGC и Reels видеоролики для бренда</title>
        <link>https://freelance.habr.com/tasks/554433</link>
        <description>Ищем продакшн коротких вертикальных роликов Shorts и TikTok. Бюджет: 50 000 руб</description>
      </item>
    </channel></rss>"""
    res_habr = freelance_monitors.monitor_source(
        "habr_freelance",
        http_get_fn=lambda *_a, **_kw: (200, rss_xml, {}),
    )
    assert res_habr["status"] == "ok"
    assert len(res_habr["rows"]) == 1
    assert res_habr["rows"][0]["source"] == "habr_freelance"
    assert res_habr["rows"][0]["language"] == "ru"
