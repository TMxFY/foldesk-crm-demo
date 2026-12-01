"""Wave C2 Multichannel Engines Tests:
1. Warmbly OSS Docker Compose + Bridge + Global Reply-Stop (TG/WA/X/Email/Trojan)
2. WhatsApp Hardening: US +1 block (Meta 131049), Reply-to-Send Circuit Breaker (<35% on >=15), Error 463 instant cooldown
3. In-House X/Twitter DM Worker: candidate loader, Rule 5 preview, <=15/acc/day cap, 1:1 proxy, Poisson jitter, fail-closed driver
4. Trojan 10s Micro-Demo Queue: ICP >= 88 gate, max_daily_approved = 15, strictly zero unapproved auto-send
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
import random
import sqlite3
from types import SimpleNamespace

import pytest

from app.db import connect, init_db, utc_now
from app.outreach import create_campaign
from app.telegram_gateway import GatewayError
from app.warmbly_bridge import (
    enqueue_leads_to_warmbly,
    global_stop_all_channels_for_lead,
    handle_warmbly_webhook,
    is_lead_globally_stopped,
    verify_warmbly_webhook_signature,
)
from app.whatsapp_gateway import (
    WhatsAppGateway,
    WhatsAppProtocol463Error,
    check_wa_reply_ratio_breaker,
    is_us_cold_wa_blocked,
    is_wa_error_463,
)
from app.x_dm_worker import (
    MAX_X_DM_PER_ACCOUNT_DAY,
    build_x_dm_preview,
    compute_poisson_jitter_seconds,
    extract_valid_x_handle,
    load_x_dm_candidates,
    run_x_dm_wave,
    send_x_dm_via_playwright,
)
from leadgen.trojan_demo_queue import (
    MAX_DAILY_APPROVED,
    TROJAN_MIN_ICP_SCORE,
    can_dispatch_trojan_item,
    decide_trojan_item,
    enqueue_trojan_candidate,
    list_trojan_preview_queue,
)
from real_session_helpers import make_protocol_wa_client_factory, make_real_whatsmeow_db


def _seed_account(conn: sqlite3.Connection, *, phone: str, provider: str = "telegram", session_path: str | None = None) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, health, provider, daily_limit, sent_today, created_at, updated_at
        ) VALUES (?, ?, 'connected', 'active', ?, 20, 0, ?, ?)
        """,
        (phone, session_path or f"data/sessions/{provider}_{phone.lstrip('+')}.session", provider, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_lead(
    conn: sqlite3.Connection,
    *,
    name: str,
    company: str,
    email: str | None = None,
    username: str | None = None,
    phone: str | None = None,
    status: str = "new",
    segment: str = "whale",
    manual_action_url: str | None = None,
    airtable_status: str | None = None,
) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO leads (
            name, company, email, username, phone, status, segment,
            manual_action_url, airtable_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (name, company, email, username, phone, status, segment, manual_action_url, airtable_status, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# 1. Warmbly Docker Compose + Bridge + Global Reply-Stop
# ---------------------------------------------------------------------------


def test_warmbly_docker_compose_isolated_and_localhost_bound():
    compose_path = Path(__file__).resolve().parent.parent / "deploy" / "warmbly" / "docker-compose.yml"
    assert compose_path.is_file()
    raw = compose_path.read_text(encoding="utf-8")

    # Localhost-only binding on 127.0.0.1:3090
    assert "127.0.0.1:3090:3000" in raw
    # Internal dedicated Postgres + Redis
    assert "postgres:16-alpine" in raw
    assert "redis:7-alpine" in raw
    assert "warmbly_internal" in raw
    # Env placeholders & crmtg webhook URL
    assert "WARMBLY_API_KEY" in raw
    assert "http://host.docker.internal:18084/api/webhooks/warmbly" in raw
    assert "host.docker.internal:host-gateway" in raw
    # Must NOT mount or touch crmtg core SQLite
    assert "crm.db" not in raw
    assert "/opt/crmtg" not in raw
    # Postgres and Redis must not publish host ports (only warmbly service publishes 127.0.0.1:3090)
    assert raw.count("ports:") == 1


def test_warmbly_enqueue_dry_run_filters_and_live_dispatch(tmp_path: Path, monkeypatch):
    conn = connect(tmp_path / "warmbly_test.db")
    init_db(conn)
    monkeypatch.delenv("WARMBLY_API_KEY", raising=False)

    lead_ok = _seed_lead(conn, name="Maya Chen", company="GlowLab", email="maya@glowlab.co")
    lead_dnc = _seed_lead(conn, name="Bob Lost", company="OldCo", email="bob@oldco.io", status="lost")
    lead_replied = _seed_lead(conn, name="Sarah Replied", company="RepCo", email="sarah@repco.io")

    tg_acc = _seed_account(conn, phone="+905551112233", provider="telegram")
    camp = create_campaign(conn, name="TG Whales", account_id=tg_acc, status="running")
    now = utc_now()
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, username, status, current_step, created_at, updated_at)
        VALUES (?, ?, 'sarahrep', 'replied', 1, ?, ?)
        """,
        (camp["id"], lead_replied, now, now),
    )
    conn.commit()

    candidates = [
        {"lead_id": lead_ok, "name": "Maya Chen", "company": "GlowLab", "email": "maya@glowlab.co"},
        {"lead_id": lead_ok, "name": "Maya Dup", "company": "GlowLab", "email": "MAYA@GLOWLAB.CO"},
        {"name": "No Email", "company": "EmptyCo", "email": ""},
        {"lead_id": lead_dnc, "name": "Bob Lost", "company": "OldCo", "email": "bob@oldco.io"},
        {"lead_id": lead_replied, "name": "Sarah", "company": "RepCo", "email": "sarah@repco.io"},
        {
            "name": "Bad Copy",
            "company": "LegacyCo",
            "email": "bad@legacyco.io",
            "body": "Try Creator" + "OS today for reels",
        },
    ]

    posted: list[tuple[str, dict, dict]] = []

    def spy_post(url: str, payload: dict, headers: dict):
        posted.append((url, payload, headers))
        return {"status_code": 200, "ok": True, "data": {"batch_id": "wb_batch_42"}}

    # Default dry_run=True (Rule 5): zero HTTP calls, strict filtering, 0 legacy brand
    dry = enqueue_leads_to_warmbly(conn, candidates, campaign_id="camp_en_1", http_post_fn=spy_post)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["enqueued"] == 0
    assert dry["eligible_count"] == 1
    assert dry["skipped_no_email"] == 1
    assert dry["skipped_duplicate"] == 1
    assert dry["skipped_dnc"] == 1
    assert dry["skipped_replied"] == 1
    assert dry["skipped_forbidden_copy"] == 1
    assert len(dry["violations"]) == 1
    assert len(dry["preview"]) == 1
    assert dry["preview"][0]["email"] == "maya@glowlab.co"
    assert "SoftUGC" in dry["preview"][0]["body"]
    assert posted == []

    # Live mode without http_post_fn and without WARMBLY_API_KEY must fail closed (never fake green)
    no_key = enqueue_leads_to_warmbly(conn, candidates, campaign_id="camp_en_1", dry_run=False)
    assert no_key["ok"] is False
    assert no_key["enqueued"] == 0
    assert no_key["errors"]

    # Live mode with HTTP 500 fails closed
    fail_live = enqueue_leads_to_warmbly(
        conn,
        candidates,
        campaign_id="camp_en_1",
        dry_run=False,
        http_post_fn=lambda u, p, h: {"status_code": 500, "ok": False, "error": "upstream_500"},
    )
    assert fail_live["ok"] is False
    assert fail_live["enqueued"] == 0

    # Live mode success records dispatch + lead_events and deduplicates repeat calls
    live = enqueue_leads_to_warmbly(
        conn,
        candidates,
        campaign_id="camp_en_1",
        dry_run=False,
        api_key="wb_live_secret",
        http_post_fn=spy_post,
    )
    assert live["ok"] is True
    assert live["dry_run"] is False
    assert live["enqueued"] == 1
    assert len(posted) == 1
    assert posted[0][0].endswith("/api/v1/campaigns/camp_en_1/leads")
    assert posted[0][2]["Authorization"] == "Bearer wb_live_secret"

    ev_row = conn.execute(
        "SELECT event_type FROM lead_events WHERE lead_id = ? AND event_type = 'warmbly_enqueued'",
        (lead_ok,),
    ).fetchone()
    assert ev_row is not None

    # Repeat call skips already-enqueued email
    repeat = enqueue_leads_to_warmbly(conn, [candidates[0]], campaign_id="camp_en_1", dry_run=True)
    assert repeat["eligible_count"] == 0
    assert repeat["skipped_duplicate"] == 1
    conn.close()


def test_warmbly_webhooks_trigger_global_stop_across_tg_wa_x_email_trojan(tmp_path: Path):
    conn = connect(tmp_path / "global_stop.db")
    init_db(conn)
    now = utc_now()

    tg_acc = _seed_account(conn, phone="+905559990001", provider="telegram")
    wa_acc = _seed_account(conn, phone="+971501112233", provider="whatsapp")
    tg_camp = create_campaign(conn, name="TG Whales", account_id=tg_acc, status="running")
    wa_camp = create_campaign(conn, name="WA GCC", account_id=wa_acc, status="running")

    # Lead 1: EMAIL_REPLY stops TG pending + WA in_progress + Email + Trojan pending
    lead1 = _seed_lead(
        conn,
        name="Alex Whale",
        company="ApexAI",
        email="alex@apexai.io",
        username="alexwhale",
        phone="+971509998877",
        status="waiting",
        segment="social_manual",
        manual_action_url="https://x.com/alexwhale",
    )
    conn.execute("UPDATE leads SET snooze_until = '2026-12-10T10:00:00' WHERE id = ?", (lead1,))
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, assigned_account_id, username, status, current_step, created_at, updated_at)
        VALUES (?, ?, ?, 'alexwhale', 'pending', 0, ?, ?)
        """,
        (tg_camp["id"], lead1, tg_acc, now, now),
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, assigned_account_id, phone, status, current_step, last_sent_at, created_at, updated_at)
        VALUES (?, ?, ?, '+971509998877', 'in_progress', 1, ?, ?, ?)
        """,
        (wa_camp["id"], lead1, wa_acc, now, now, now),
    )
    conn.commit()

    # Also enqueue a Trojan demo item for lead1
    trojan_res = enqueue_trojan_candidate(
        conn, {"lead_id": lead1, "company": "ApexAI", "icp_score": 93, "contact_handle": "alexwhale"}
    )
    assert trojan_res["enqueued"] is True

    # Trigger EMAIL_REPLY webhook (resolved by email alone!)
    wh_reply = handle_warmbly_webhook(
        conn,
        {
            "event": "EMAIL_REPLY",
            "email": "alex@apexai.io",
            "reply_text": "Sure, send the 3 demo reels",
            "campaign_id": "wb_1",
        },
    )
    assert wh_reply["ok"] is True
    assert wh_reply["handled"] is True
    assert wh_reply["event_type"] == "EMAIL_REPLY"
    assert wh_reply["global_stop_triggered"] is True
    assert wh_reply["stopped_recipients"] == 2

    recs = conn.execute(
        "SELECT status FROM campaign_recipients WHERE lead_id = ?", (lead1,)
    ).fetchall()
    assert {r["status"] for r in recs} == {"replied"}

    l1_after = conn.execute("SELECT status, snooze_until FROM leads WHERE id = ?", (lead1,)).fetchone()
    assert l1_after["status"] == "talking"
    assert l1_after["snooze_until"] is None

    t1_after = conn.execute("SELECT status FROM trojan_demo_queue WHERE lead_id = ?", (lead1,)).fetchone()
    assert t1_after["status"] == "stopped"

    ev1 = conn.execute(
        "SELECT event_type, meta_json FROM lead_events WHERE lead_id = ? AND event_type = 'global_reply_stop'",
        (lead1,),
    ).fetchone()
    assert ev1 is not None
    assert "email_reply" in ev1["meta_json"]

    # Lead 2: EMAIL_BOUNCE stops TG pending (marked failed, not replied)
    lead2 = _seed_lead(conn, name="Bounce User", company="BCo", email="dead@bco.io", status="new")
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, assigned_account_id, status, current_step, created_at, updated_at)
        VALUES (?, ?, ?, 'pending', 0, ?, ?)
        """,
        (tg_camp["id"], lead2, tg_acc, now, now),
    )
    conn.commit()
    wh_bounce = handle_warmbly_webhook(conn, {"event": "EMAIL_BOUNCE", "lead_id": lead2, "email": "dead@bco.io"})
    assert wh_bounce["event_type"] == "EMAIL_BOUNCE"
    assert wh_bounce["stopped_recipients"] == 1
    r2 = conn.execute("SELECT status, error_text FROM campaign_recipients WHERE lead_id = ?", (lead2,)).fetchone()
    assert r2["status"] == "failed"
    assert "email_bounce" in (r2["error_text"] or "")

    # Lead 3: EMAIL_UNSUBSCRIBE marks DNC (lost/Cancelled) and stops pending recipients
    lead3 = _seed_lead(conn, name="Opt Out", company="OptCo", email="stop@optco.io", status="waiting")
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, assigned_account_id, status, current_step, created_at, updated_at)
        VALUES (?, ?, ?, 'pending', 0, ?, ?)
        """,
        (tg_camp["id"], lead3, tg_acc, now, now),
    )
    conn.commit()
    wh_unsub = handle_warmbly_webhook(conn, {"event": "EMAIL_UNSUBSCRIBE", "email": "stop@optco.io"})
    assert wh_unsub["event_type"] == "EMAIL_UNSUBSCRIBE"
    assert wh_unsub["stopped_recipients"] == 1
    l3_after = conn.execute("SELECT status, airtable_status FROM leads WHERE id = ?", (lead3,)).fetchone()
    assert l3_after["status"] == "lost"
    assert l3_after["airtable_status"] == "Cancelled"
    stopped_flag, _ = is_lead_globally_stopped(conn, lead_id=lead3)
    assert stopped_flag is True

    # Non-stop event ignored cleanly
    wh_open = handle_warmbly_webhook(conn, {"event": "EMAIL_OPEN", "email": "alex@apexai.io"})
    assert wh_open["handled"] is False
    assert wh_open["global_stop_triggered"] is False

    # HMAC signature helper
    raw_body = b'{"event":"EMAIL_REPLY"}'
    sig = hmac.new(b"topsecret", raw_body, hashlib.sha256).hexdigest()
    assert verify_warmbly_webhook_signature(raw_body, f"sha256={sig}", "topsecret") is True
    assert verify_warmbly_webhook_signature(raw_body, "sha256=deadbeef", "topsecret") is False
    conn.close()


# ---------------------------------------------------------------------------
# 2. WhatsApp Gateway Hardening (US +1 Block, Reply Ratio Breaker, Error 463)
# ---------------------------------------------------------------------------


def test_whatsapp_us_plus1_cold_block_and_csw_allowance(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    monkeypatch.delenv("CRMTG_BLOCK_US_COLD_WA", raising=False)

    # Default WAHA mode: +1 US/NANPA is UNBLOCKED; opt-in Meta 131049 flag still enforces strict block
    assert is_us_cold_wa_blocked("+14155550199") == (False, "allowed_us_waha_unblocked")
    assert is_us_cold_wa_blocked("+1 (212) 555-0144")[0] is False
    assert is_us_cold_wa_blocked("+14155550199", enforce_meta_131049=True) == (
        True,
        "blocked_us_nanpa_meta_131049",
    )
    assert is_us_cold_wa_blocked("+1 (212) 555-0144", enforce_meta_131049=True)[0] is True
    assert is_us_cold_wa_blocked("14155550199", enforce_meta_131049=True)[0] is True
    assert is_us_cold_wa_blocked("0014155550199", enforce_meta_131049=True)[0] is True
    assert is_us_cold_wa_blocked("+14155550199", active_inbound_csw=True, enforce_meta_131049=True) == (
        False,
        "allowed_active_inbound_csw",
    )

    for non_us in ("+971501234567", "+966501234567", "+447700900111", "+31648462612", "+5511999998888", "+79001234567"):
        blocked, reason = is_us_cold_wa_blocked(non_us)
        assert blocked is False, f"Non-US {non_us} must be allowed, got {reason}"

    # Integration with WhatsAppGateway.send_message
    db_path = tmp_path / "wa_us_block.db"
    conn = connect(db_path)
    init_db(conn)
    sess = make_real_whatsmeow_db(tmp_path / "wa_uk.session", jid="447700900111:1@s.whatsapp.net")
    _seed_account(conn, phone="+447700900111", provider="whatsapp", session_path=str(sess))
    factory, records = make_protocol_wa_client_factory(
        registered_phones={"+14155550199", "+971501234567"},
    )
    gw = WhatsAppGateway(client_factory=factory, db_path=db_path)

    # Default WAHA mode ALLOWS cold outbound to +1 US numbers
    rec_us = asyncio.run(
        gw.send_message(str(sess), "+14155550199", "Hey, SoftUGC outreach", simulate_typing=False)
    )
    assert rec_us["external_message_id"]
    assert len(records["sent_messages"]) == 1

    # Opt-in Meta 131049 env flag (CRMTG_BLOCK_US_COLD_WA=1) blocks cold +1 BEFORE checking WA or sending
    monkeypatch.setenv("CRMTG_BLOCK_US_COLD_WA", "1")
    before_checks = len(records["checked_numbers"])
    with pytest.raises(GatewayError, match=r"131049|US/NANPA|\+1"):
        asyncio.run(gw.send_message(str(sess), "+14155550199", "Hey, cold pitch", simulate_typing=False))
    assert len(records["checked_numbers"]) == before_checks
    assert len(records["sent_messages"]) == 1

    # Active inbound CSW reply to +1 IS allowed even when CRMTG_BLOCK_US_COLD_WA=1
    rec_csw = asyncio.run(
        gw.send_message(
            str(sess),
            "+14155550199",
            "Thanks for reaching out!",
            simulate_typing=False,
            active_inbound_csw=True,
        )
    )
    assert rec_csw["external_message_id"]
    assert len(records["sent_messages"]) == 2

    # Non-US (UAE GCC) cold outbound IS allowed
    rec_gcc = asyncio.run(
        gw.send_message(str(sess), "+971501234567", "Hey from SoftUGC", simulate_typing=False)
    )
    assert rec_gcc["external_message_id"]
    assert len(records["sent_messages"]) == 3

    asyncio.run(gw.close_all())
    conn.close()


def test_whatsapp_reply_ratio_circuit_breaker(tmp_path: Path):
    conn = connect(tmp_path / "wa_breaker.db")
    init_db(conn)
    now = utc_now()

    acc_small = _seed_account(conn, phone="+971500000001", provider="whatsapp")
    acc_healthy = _seed_account(conn, phone="+971500000002", provider="whatsapp")
    acc_bad = _seed_account(conn, phone="+971500000003", provider="whatsapp")
    camp = create_campaign(conn, name="WA GCC Wave", account_id=acc_bad, status="running")

    # acc_small: 10 sends, 0 replies (< min_sends=15 -> must NOT trip)
    for i in range(10):
        conn.execute(
            "INSERT INTO campaign_recipients (campaign_id, sent_account_id, phone, status, current_step, last_sent_at, created_at, updated_at) VALUES (?, ?, ?, 'completed', 1, ?, ?, ?)",
            (camp["id"], acc_small, f"+9715010000{i:02d}", now, now, now),
        )

    # acc_healthy: 15 sends, 6 replies (40% >= 35% -> must NOT trip)
    for i in range(15):
        st = "replied" if i < 6 else "completed"
        conn.execute(
            "INSERT INTO campaign_recipients (campaign_id, sent_account_id, phone, status, current_step, last_sent_at, created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
            (camp["id"], acc_healthy, f"+9715020000{i:02d}", st, now, now, now),
        )

    # acc_bad: 15 sends, 4 replies (26.7% < 35% -> MUST trip and auto-pause!)
    for i in range(15):
        st = "replied" if i < 4 else "completed"
        conn.execute(
            "INSERT INTO campaign_recipients (campaign_id, sent_account_id, phone, status, current_step, last_sent_at, created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
            (camp["id"], acc_bad, f"+9715030000{i:02d}", st, now, now, now),
        )
    conn.commit()

    res_small = check_wa_reply_ratio_breaker(conn, acc_small)
    assert res_small["tripped"] is False
    assert res_small["sends"] == 10

    res_healthy = check_wa_reply_ratio_breaker(conn, acc_healthy)
    assert res_healthy["tripped"] is False
    assert res_healthy["reply_ratio"] == pytest.approx(0.4, abs=1e-3)

    res_bad = check_wa_reply_ratio_breaker(conn, acc_bad)
    assert res_bad["tripped"] is True
    assert res_bad["paused"] is True
    assert res_bad["state"] == "cooldown"
    assert res_bad["reply_ratio"] < 0.35

    acc_row = conn.execute("SELECT health, last_error FROM accounts WHERE id = ?", (acc_bad,)).fetchone()
    assert acc_row["health"] == "frozen"
    assert "wa_reply_ratio_breaker" in (acc_row["last_error"] or "")
    kv_row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?", (f"account_cooldown_until:{acc_bad}",)
    ).fetchone()
    assert kv_row is not None and float(kv_row["value"]) > 0
    conn.close()


def test_whatsapp_error_463_instant_stop_no_retry(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")

    # Detector accuracy (no phone false positives!)
    assert is_wa_error_463("Error 463: device timelock") is True
    assert is_wa_error_463("WA status 463") is True
    assert is_wa_error_463("temporary timelock applied") is True
    assert is_wa_error_463("463") is True
    assert is_wa_error_463("+1 463 555 0199") is False
    assert is_wa_error_463("Socket timeout") is False

    db_path = tmp_path / "wa_463.db"
    conn = connect(db_path)
    init_db(conn)
    sess = make_real_whatsmeow_db(tmp_path / "wa_463.session", jid="971501234567:1@s.whatsapp.net")
    acc_id = _seed_account(conn, phone="+971501234567", provider="whatsapp", session_path=str(sess))

    send_attempts = {"count": 0}
    base_factory, _records = make_protocol_wa_client_factory(registered_phones={"+971559991122"})

    class _Error463Client(base_factory):
        async def send_message(self, to: str, message: str):
            send_attempts["count"] += 1
            raise RuntimeError("WhatsApp protocol Error 463: account timelock")

    gw = WhatsAppGateway(client_factory=_Error463Client, db_path=db_path)

    with pytest.raises(WhatsAppProtocol463Error, match="463"):
        asyncio.run(gw.send_message(str(sess), "+971559991122", "First touch", simulate_typing=False))

    # Zero retries!
    assert send_attempts["count"] == 1

    # DB account immediately marked frozen + cooldown
    acc_row = conn.execute("SELECT health, last_error FROM accounts WHERE id = ?", (acc_id,)).fetchone()
    assert acc_row["health"] == "frozen"
    assert "463" in (acc_row["last_error"] or "")
    kv_row = conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?", (f"account_cooldown_until:{acc_id}",)
    ).fetchone()
    assert kv_row is not None and float(kv_row["value"]) > 0

    # Gateway session health reflects cooldown and blocks subsequent send without hitting client
    health = asyncio.run(gw.session_health(str(sess)))
    assert health["health"] == "frozen"
    with pytest.raises(WhatsAppProtocol463Error):
        asyncio.run(gw.send_message(str(sess), "+971559991122", "Second touch", simulate_typing=False))
    assert send_attempts["count"] == 1

    asyncio.run(gw.close_all())
    conn.close()


# ---------------------------------------------------------------------------
# 3. X/Twitter DM Worker (50 DM/day, <=15/acc, 1:1 proxy, Poisson jitter)
# ---------------------------------------------------------------------------


def test_x_dm_worker_candidates_preview_caps_proxy_and_fail_closed(tmp_path: Path):
    conn = connect(tmp_path / "xdm.db")
    init_db(conn)
    state_dir = tmp_path / "leadgen_state"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Handle parser sanity
    assert extract_valid_x_handle("https://x.com/founder_one?s=21") == "founder_one"
    assert extract_valid_x_handle("https://twitter.com/@growth_ceo") == "growth_ceo"
    assert extract_valid_x_handle("https://x.com/home") == ""
    assert extract_valid_x_handle("https://x.com/search") == ""

    # Seed social_manual leads in DB: 1 active, 1 globally stopped, 1 already lost
    l_active = _seed_lead(
        conn,
        name="Liam Brooks",
        company="FitPulse App",
        email="liam@fitpulse.app",
        segment="social_manual",
        manual_action_url="https://x.com/liam_fitpulse",
    )
    l_stopped = _seed_lead(
        conn,
        name="Stopped Founder",
        company="StopApp",
        email="stop@stopapp.io",
        segment="social_manual",
        manual_action_url="https://x.com/stopped_guy",
    )
    _seed_lead(
        conn,
        name="Lost Guy",
        company="LostCo",
        status="lost",
        segment="social_manual",
        manual_action_url="https://x.com/lost_guy",
    )
    global_stop_all_channels_for_lead(conn, l_stopped, reason="email_reply", source_channel="email")

    # Seed direct_x_leads.jsonl (20 valid high-ICP leads + 1 already sent + 1 invalid path)
    dx_rows = [
        {"company": "AlreadySent", "founder_x": "@already_sent", "x_dm_sent_at": utc_now(), "icp_score": 95},
        {"company": "InvalidPath", "x_url": "https://x.com/explore", "icp_score": 95},
        {
            "company": "FatigueBrand",
            "name": "Noah Vance",
            "founder_x": "https://x.com/noah_fatigue",
            "icp_score": 94,
            "creative_fatigue_days": 28,
            "category": "D2C Skincare",
        },
    ]
    for i in range(1, 20):
        dx_rows.append(
            {
                "company": f"ScaleApp{i}",
                "name": f"Alex{i}",
                "founder_x": f"@whale_x_{i}",
                "icp_score": 92 - (i * 0.1),
                "category": "Consumer AI",
            }
        )
    (state_dir / "direct_x_leads.jsonl").write_text(
        "\n".join(json.dumps(r) for r in dx_rows) + "\n",
        encoding="utf-8",
    )

    cands = load_x_dm_candidates(conn, state_dir, limit=50)
    handles = [c["x_handle"] for c in cands]
    assert "liam_fitpulse" in handles
    assert "noah_fatigue" in handles
    assert "stopped_guy" not in handles
    assert "lost_guy" not in handles
    assert "already_sent" not in handles
    assert len(cands) == 21  # 1 DB + 20 JSONL

    # Rule 5 preview (default 5, humanized SoftUGC, 0 legacy brand, 0 needy, 0 Cyrillic, 0 AI character, 0 dashes)
    previews = build_x_dm_preview(cands)
    assert len(previews) == 5
    for p in previews:
        assert p["has_legacy_brand"] is False
        assert p["has_needy_language"] is False
        assert "SoftUGC" in p["dm_text"]
        assert "ai character" not in p["dm_text"].lower() and "ai brand character" not in p["dm_text"].lower()
        assert "—" not in p["dm_text"] and "–" not in p["dm_text"] and "--" not in p["dm_text"]
        assert "28d" in previews[0]["dm_text"]  # highest ICP FatigueBrand cites 28d fatigue

    # Russian categories & Cyrillic pain signals NEVER leak into English X DM copy
    ru_previews = build_x_dm_preview(
        [
            {
                "x_handle": "funded_founder",
                "name": "Alex",
                "company": "ApexProp",
                "category": "Проп трейдинг",
                "pain_signal": "ищем таргетолога срочно",
            },
            {
                "x_handle": "cex_founder",
                "name": "Иван",
                "company": "NovaEx",
                "category": "CEX / биржа",
            },
            {
                "x_handle": "misc_ru_founder",
                "name": "Sam",
                "company": "GlowDrop",
                "category": "Инвестиции и компании",
            },
            {
                "x_handle": "ai_ru_founder",
                "name": "Max",
                "company": "SynthFace",
                "category": "ИИ-сервис",
            },
        ]
    )
    assert len(ru_previews) == 4
    assert "prop trading" in ru_previews[0]["dm_text"]
    assert "crypto exchange" in ru_previews[1]["dm_text"]
    assert "consumer" in ru_previews[2]["dm_text"]
    assert "consumer AI" not in ru_previews[2]["dm_text"]
    assert "consumer AI" in ru_previews[3]["dm_text"]
    for rp in ru_previews:
        assert not any("\u0400" <= ch <= "\u04FF" for ch in rp["dm_text"])

    # Poisson jitter bounds & variance
    rng = random.Random(42)
    samples = [compute_poisson_jitter_seconds(180.0, rng=rng) for _ in range(25)]
    assert all(35.0 <= s <= 600.0 for s in samples)
    assert len(set(samples)) > 10

    # Proxy validation: missing proxy & duplicate proxy (not 1:1) MUST be rejected!
    accounts = [
        {"id": "x1", "proxy_url": "socks5://u:p@198.51.100.10:1080"},
        {"id": "x_dup", "proxy_url": "socks5://u:p@198.51.100.10:1080"},  # duplicate -> rejected!
        {"id": "x_noproxy", "proxy_url": ""},  # missing -> rejected!
    ]

    # Dry run: zero sends, enforces <= 15/account/day even if caller passes 25!
    dry = run_x_dm_wave(
        conn,
        accounts,
        cands,
        dry_run=True,
        max_per_account_day=25,  # must clamp to MAX_X_DM_PER_ACCOUNT_DAY (15)
        rng=random.Random(7),
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["max_per_account_day"] == MAX_X_DM_PER_ACCOUNT_DAY == 15
    assert dry["eligible_accounts"] == 1
    assert len(dry["skipped_accounts"]) == 2
    assert dry["planned"] == 15
    assert dry["sent"] == 0
    assert dry["skipped_cap"] == 6
    assert len(dry["jitter_delays_sec"]) == 14

    # Live run with pluggable send_fn & sleep capture
    sent_log: list[tuple[str, str]] = []
    sleeps: list[float] = []

    def fake_send_ok(acc: dict, cand: dict, text: str) -> dict:
        sent_log.append((acc["id"], cand["x_handle"]))
        return {"ok": True, "delivered": True, "message_id": f"dm_{len(sent_log)}"}

    live = run_x_dm_wave(
        conn,
        accounts,
        cands,
        dry_run=False,
        max_per_account_day=20,  # clamped to 15
        send_fn=fake_send_ok,
        sleep_fn=sleeps.append,
        rng=random.Random(99),
    )
    assert live["ok"] is True
    assert live["sent"] == 15
    assert live["failed"] == 0
    assert live["per_account_counts"]["x1"] == 15
    assert len(sleeps) == 14

    # Running again same day with x1 hits DB daily cap -> 0 sent
    second_wave = run_x_dm_wave(
        conn,
        [{"id": "x1", "proxy_url": "socks5://u:p@198.51.100.10:1080"}],
        [{"x_handle": "fresh_lead_99", "company": "FreshCo"}],
        dry_run=False,
        send_fn=fake_send_ok,
    )
    assert second_wave["sent"] == 0
    assert second_wave["skipped_cap"] == 1

    # Fail-closed: send_fn returning ok=False MUST NOT be counted as sent
    bad_wave = run_x_dm_wave(
        conn,
        [{"id": "x2", "proxy_url": "http://u:p@198.51.100.20:8080"}],
        [{"x_handle": "fail_target", "company": "FailCo"}],
        dry_run=False,
        send_fn=lambda a, c, t: {"ok": False, "error": "dm_closed"},
    )
    assert bad_wave["ok"] is False
    assert bad_wave["sent"] == 0
    assert bad_wave["failed"] == 1

    # Live Playwright driver fails closed when cookies are missing (NEVER fakes green!)
    with pytest.raises(Exception, match="cookies|proxy"):
        send_x_dm_via_playwright(
            {"id": "x3", "proxy_url": "http://u:p@198.51.100.30:8080"},
            {"x_handle": "someone"},
            "Hey — SoftUGC test",
        )
    conn.close()


# ---------------------------------------------------------------------------
# 4. Trojan 10s Micro-Demo Queue (ICP >= 88, Cap 15/day, Zero Auto-Send)
# ---------------------------------------------------------------------------


def test_trojan_demo_queue_icp_gate_cap_15_and_zero_auto_send(tmp_path: Path):
    conn = connect(tmp_path / "trojan.db")
    init_db(conn)

    # Below ICP 88 rejected
    low = enqueue_trojan_candidate(conn, {"company": "SmallCo", "icp_score": 87.9})
    assert low["ok"] is False
    assert low["enqueued"] is False
    assert low["reason"] == "icp_below_tier1_threshold"
    assert TROJAN_MIN_ICP_SCORE == 88

    # Legacy brand copy rejected
    bad_brand = enqueue_trojan_candidate(
        conn,
        {
            "company": "WhaleCo",
            "website": "https://whaleco.com",
            "icp_score": 95,
            "script_10s": "Made with Creator" + "OS engine",
        },
    )
    assert bad_brand["ok"] is False
    assert bad_brand["reason"] == "legacy_brand_forbidden_softugc_only"

    # Strict high-LTV brand quality filters: reject memecoins, small agencies, and website-less leads even at ICP 96!
    meme_src = enqueue_trojan_candidate(
        conn,
        {
            "company": "PepeMoon",
            "website": "https://pepemoon.io",
            "lead_source": "dexscreener_boosts",
            "icp_score": 96,
        },
    )
    assert meme_src["enqueued"] is False
    assert meme_src["reason"] == "blocked_low_ltv_source:dexscreener_boosts"

    agency_kw = enqueue_trojan_candidate(
        conn,
        {
            "company": "ViralClipLab",
            "website": "https://viralcliplab.com",
            "category": "SMM Agency",
            "icp_score": 95,
        },
    )
    assert agency_kw["enqueued"] is False
    assert agency_kw["reason"] == "blocked_low_ltv_keyword:smm agency"

    no_site = enqueue_trojan_candidate(
        conn,
        {
            "company": "MysteryBrand",
            "email": "founder@gmail.com",
            "icp_score": 94,
        },
    )
    assert no_site["enqueued"] is False
    assert no_site["reason"] == "missing_verified_brand_website"

    social_only_site = enqueue_trojan_candidate(
        conn,
        {
            "company": "OnlyTgBrand",
            "website": "https://t.me/onlytgbrand",
            "icp_score": 94,
        },
    )
    assert social_only_site["enqueued"] is False
    assert social_only_site["reason"] == "missing_verified_brand_website"

    # Regression for P1 #1 (removeprefix('www.') vs lstrip('www.')): domains starting with 'w' pass!
    w_brand = enqueue_trojan_candidate(
        conn,
        {
            "company": "WhoopWear",
            "website": "https://wx.com",
            "email": "founder@wme.com",
            "icp_score": 93,
        },
    )
    assert w_brand["enqueued"] is True
    assert w_brand["item"]["website"] == "https://wx.com"

    # Regression for P1 #2: social url in leads.url does NOT shadow valid leads.company_domain
    social_plus_domain_lid = _seed_lead(
        conn,
        name="Maya Brand",
        company="GlowLabs",
        username="maya_glowlabs",
    )
    conn.execute(
        "UPDATE leads SET url = 'https://t.me/glowlabs_official', company_domain = 'glowlabs.co' WHERE id = ?",
        (social_plus_domain_lid,),
    )
    conn.commit()
    social_plus_domain = enqueue_trojan_candidate(
        conn,
        {"lead_id": social_plus_domain_lid, "company": "GlowLabs", "icp_score": 92},
    )
    assert social_plus_domain["enqueued"] is True
    assert social_plus_domain["item"]["website"] == "glowlabs.co"

    # Regression for P2 #1: blocked DB lead_source cannot be shadowed by caller source="direct_x_leads"
    meme_lid = _seed_lead(
        conn,
        name="Shadow Meme",
        company="RugToken",
        username="rug_dev",
    )
    conn.execute(
        "UPDATE leads SET lead_source = 'dexscreener_boosts', company_domain = 'rugtoken.io' WHERE id = ?",
        (meme_lid,),
    )
    conn.commit()
    shadowed = enqueue_trojan_candidate(
        conn,
        {"lead_id": meme_lid, "company": "RugToken", "source": "direct_x_leads", "icp_score": 95},
    )
    assert shadowed["enqueued"] is False
    assert shadowed["reason"] == "blocked_low_ltv_source:dexscreener_boosts"

    # Clean up extra regression rows before exact 15/day approval cap loop below
    conn.execute("DELETE FROM trojan_demo_queue")
    conn.commit()

    # Enqueue 16 Tier-1 whales (ICP >= 88)
    item_ids: list[int] = []
    for i in range(16):
        res = enqueue_trojan_candidate(
            conn,
            {
                "company": f"WhaleBrand{i}",
                "website": f"https://whale{i}.com",
                "contact_handle": f"founder_{i}",
                "icp_score": 88 + (i % 10),
                "product_hook": f"hero SKU #{i}",
            },
        )
        assert res["ok"] is True
        assert res["enqueued"] is True
        assert res["auto_sent"] is False
        assert res["item"]["status"] == "pending"
        assert res["item"]["auto_send"] is False
        assert res["item"]["can_send"] is False
        item_ids.append(int(res["item"]["id"]))

    # Unapproved item CANNOT be dispatched (strictly zero unapproved auto-send)
    ok_disp, disp_reason = can_dispatch_trojan_item(conn, item_ids[0])
    assert ok_disp is False
    assert disp_reason == "unapproved_status:pending"

    # SQLite CHECK constraint forbids auto_send=1 at DB level
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE trojan_demo_queue SET auto_send = 1 WHERE id = ?", (item_ids[0],))

    # Invalid decision rejected
    with pytest.raises(ValueError):
        decide_trojan_item(conn, item_ids[0], "auto_send")

    # Approve first 15 items -> all succeed up to MAX_DAILY_APPROVED == 15
    assert MAX_DAILY_APPROVED == 15
    for idx in range(15):
        dec = decide_trojan_item(conn, item_ids[idx], "approved", note=f"Looks sharp #{idx}")
        assert dec["ok"] is True
        assert dec["decision"] == "approved"
        assert dec["auto_sent"] is False
        assert dec["approved_today"] == idx + 1

    # Approved item is now eligible for manual dispatch
    ok_after, reason_after = can_dispatch_trojan_item(conn, item_ids[0])
    assert ok_after is True
    assert reason_after == "approved_for_manual_dispatch"

    # 16th approval MUST be blocked by hard daily cap 15!
    over_cap = decide_trojan_item(conn, item_ids[15], "approved", note="Try #16")
    assert over_cap["ok"] is False
    assert over_cap["error"] == "daily_approval_cap_reached"
    assert over_cap["approved_today"] == 15
    assert over_cap["item"]["status"] == "pending"

    # Rejection still works even when approval cap is full
    rej = decide_trojan_item(conn, item_ids[15], "rejected", note="Weak hook")
    assert rej["ok"] is True
    assert rej["decision"] == "rejected"
    assert can_dispatch_trojan_item(conn, item_ids[15])[0] is False

    q = list_trojan_preview_queue(conn, status="all")
    assert q["ok"] is True
    assert q["approved_today"] == 15
    assert q["remaining_daily_quota"] == 0
    assert q["auto_send_enabled"] is False
    conn.close()
