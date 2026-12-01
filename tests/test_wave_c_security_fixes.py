from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from app.accounts import acquire_single_session_lease, release_single_session_lease
from app.db import connect, init_db, utc_now, utc_today
from app.funnel_analytics import record_calcom_booking
from app.outreach import create_campaign
from app.security import _requires_admin_role, register_security_middleware
from app.tg_outreach_guards import (
    detect_and_cooldown_unread_drop,
    failover_dead_account_pending,
    is_private_human_tg_target,
    run_wal_immediate,
)
from app.warmbly_bridge import (
    STOP_AIRTABLE_STATUSES,
    STOP_LEAD_STATUSES,
    _default_http_post,
    enqueue_leads_to_warmbly,
    ensure_warmbly_tables,
    is_lead_globally_stopped,
    verify_warmbly_webhook_signature,
)
from app.whatsapp_gateway import (
    GatewayError,
    WhatsAppGateway,
    WhatsAppProtocol463Error,
    is_us_cold_wa_blocked,
)
from app.x_dm_worker import (
    _CLOSED_AIRTABLE_STATUSES,
    _CLOSED_LEAD_STATUSES,
    _proxy_identity_key,
    ensure_x_dm_tables,
    load_x_dm_candidates,
    run_x_dm_wave,
    send_x_dm_via_playwright,
)
from leadgen import dexscreener_leads, rootdata_leads
from leadgen.trojan_demo_queue import enqueue_trojan_candidate
from real_session_helpers import make_protocol_wa_client_factory, make_real_whatsmeow_db


def _seed_account(
    conn: sqlite3.Connection,
    *,
    phone: str,
    provider: str = "telegram",
    session_path: str | None = None,
    status: str = "connected",
    health: str = "active",
    daily_limit: int = 20,
) -> int:
    now = utc_now()
    sess = session_path or f"data/sessions/sec_{provider}_{abs(hash(phone)) % 100000}.session"
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, provider, health, daily_limit, sent_today, sent_date, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
        """,
        (phone, sess, status, provider, health, daily_limit, utc_today(), now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_lead(
    conn: sqlite3.Connection,
    *,
    name: str = "Alex Founder",
    company: str = "ScaleCo",
    email: str = "alex@scaleco.io",
    username: str = "alex_scale",
    phone: str = "+971501112233",
    status: str = "new",
    airtable_status: str | None = None,
    segment: str = "whale",
    manual_action_url: str | None = None,
) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO leads (
            name, company, email, username, phone, status, segment, manual_action_url, airtable_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (name, company, email, username, phone, status, segment, manual_action_url, airtable_status, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# 1. P0 #1 Webhooks & P1 RBAC
# ---------------------------------------------------------------------------


def test_webhook_exempt_from_ua_and_origin_csrf_403(monkeypatch):
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    app = FastAPI()
    register_security_middleware(app)

    @app.post("/api/webhooks/calcom")
    async def _cal_hook(request: Request):
        return {"ok": True, "hook": "calcom"}

    @app.post("/api/webhooks/warmbly")
    async def _wb_hook(request: Request):
        return {"ok": True, "hook": "warmbly"}

    @app.post("/api/leads")
    async def _leads_post():
        return {"ok": True}

    client = TestClient(app)

    for path in ("/api/webhooks/calcom", "/api/webhooks/warmbly"):
        for ua in ("curl/8.4.0", "python-requests/2.31.0", "Go-http-client/1.1", ""):
            resp = client.post(
                path,
                json={"event": "ping"},
                headers={
                    "user-agent": ua,
                    "origin": "https://external-webhook-sender.example",
                    "host": "crm.softugc.com",
                    "x-cal-signature-256": "abc123",
                    "x-warmbly-signature": "sha256=abc123",
                },
            )
            assert resp.status_code == 200, f"{path} with UA={ua!r} was unexpectedly blocked: {resp.status_code} {resp.text}"

    # Non-webhook endpoints MUST still enforce UA & cross-origin CSRF 403!
    r_ua = client.post("/api/leads", json={}, headers={"user-agent": "curl/8.4.0"})
    assert r_ua.status_code == 403
    r_csrf = client.post(
        "/api/leads",
        json={},
        headers={
            "user-agent": "Mozilla/5.0",
            "origin": "https://evil.example",
            "host": "crm.softugc.com",
        },
    )
    assert r_csrf.status_code == 403


def test_rbac_requires_admin_for_account_failover_and_trojan_decision(tmp_path: Path, monkeypatch):
    assert _requires_admin_role("/api/accounts/12/failover", "POST") is True
    assert _requires_admin_role("/api/accounts/12/failover/", "POST") is True
    assert _requires_admin_role("/api/trojan/42/decision", "POST") is True
    assert _requires_admin_role("/api/trojan/42/decision/", "POST") is True
    assert _requires_admin_role("/api/accounts/12/failover", "GET") is False
    assert _requires_admin_role("/api/trojan/42/decision", "GET") is False
    # Gate X invariant: account delete & purge-dead remain accessible to non-admin roles
    assert _requires_admin_role("/api/accounts/12", "DELETE") is False
    assert _requires_admin_role("/api/accounts/purge-dead", "POST") is False

    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    conn = connect(tmp_path / "rbac_test.db")
    init_db(conn)

    from app import security as sec_mod

    app = FastAPI()
    app.state.conn = conn
    register_security_middleware(app)

    @app.post("/api/accounts/{account_id}/failover")
    async def _failover(account_id: int):
        return {"ok": True, "account_id": account_id}

    @app.post("/api/trojan/{item_id}/decision")
    async def _decision(item_id: int):
        return {"ok": True, "item_id": item_id}

    monkeypatch.setattr(
        sec_mod,
        "_resolve_request_user",
        lambda _req: {"id": 9, "username": "operator", "role": "manager"},
    )
    client = TestClient(app)
    hdrs = {"user-agent": "Mozilla/5.0", "cookie": "foldesk_auth=dummy"}

    r_fail = client.post("/api/accounts/7/failover", headers=hdrs)
    assert r_fail.status_code == 403
    r_troj = client.post("/api/trojan/7/decision", headers=hdrs)
    assert r_troj.status_code == 403

    monkeypatch.setattr(
        sec_mod,
        "_resolve_request_user",
        lambda _req: {"id": 1, "username": "boss", "role": "admin"},
    )
    assert client.post("/api/accounts/7/failover", headers=hdrs).status_code == 200
    assert client.post("/api/trojan/7/decision", headers=hdrs).status_code == 200
    conn.close()


def test_warmbly_hmac_signature_strict_fail_closed():
    raw_body = b'{"event":"EMAIL_REPLY","email":"founder@brand.io"}'
    secret = "whsec_super_strong_secret_987"
    valid_hex = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    assert verify_warmbly_webhook_signature(raw_body, f"sha256={valid_hex}", secret) is True
    assert verify_warmbly_webhook_signature(raw_body, valid_hex, secret) is True
    assert verify_warmbly_webhook_signature(raw_body, f"SHA256={valid_hex.upper()}", secret) is True

    # Raw secret fallback MUST be rejected
    assert verify_warmbly_webhook_signature(raw_body, secret, secret) is False
    assert verify_warmbly_webhook_signature(raw_body, f"sha256={secret}", secret) is False
    # Missing / empty secret MUST fail CLOSED (never return True!)
    assert verify_warmbly_webhook_signature(raw_body, f"sha256={valid_hex}", "") is False
    assert verify_warmbly_webhook_signature(raw_body, f"sha256={valid_hex}", None) is False
    assert verify_warmbly_webhook_signature(raw_body, "", "") is False
    # Missing / invalid signature when secret is configured MUST fail CLOSED
    assert verify_warmbly_webhook_signature(raw_body, "", secret) is False
    assert verify_warmbly_webhook_signature(raw_body, None, secret) is False
    assert verify_warmbly_webhook_signature(raw_body, "sha256=" + "0" * 64, secret) is False
    assert verify_warmbly_webhook_signature(raw_body + b" ", f"sha256={valid_hex}", secret) is False


def test_warmbly_docker_compose_hardened_pg_password_and_loopback_config():
    compose_path = Path(__file__).resolve().parent.parent / "deploy" / "warmbly" / "docker-compose.yml"
    raw = compose_path.read_text(encoding="utf-8")

    assert "change_me_warmbly_pg" not in raw
    assert raw.count("${WARMBLY_PG_PASSWORD:?set in .env}") == 2
    assert "WARMBLY_WEBHOOK_URL: ${WARMBLY_WEBHOOK_URL:-https://crm.softugc.com/api/webhooks/warmbly}" in raw
    assert "127.0.0.1:18084" in raw


# ---------------------------------------------------------------------------
# 2. P0 #2 Global Stop Sync (Cal.com call_booked + aligned status sets)
# ---------------------------------------------------------------------------


def test_calcom_call_booked_triggers_global_stop_all_channels(tmp_path: Path):
    conn = connect(tmp_path / "calcom_global_stop.db")
    init_db(conn)
    ensure_warmbly_tables(conn)
    ensure_x_dm_tables(conn)
    now = utc_now()

    lead_id = _seed_lead(
        conn,
        name="Elena Vance",
        company="PulseWear",
        email="elena@pulsewear.io",
        username="elena_pulse",
        phone="+971509998877",
        segment="social_manual",
        manual_action_url="https://x.com/elena_pulse",
    )

    tg_acc = _seed_account(conn, phone="+905551230001", provider="telegram")
    wa_acc = _seed_account(conn, phone="+971501230002", provider="whatsapp")
    tg_camp = create_campaign(conn, name="TG Whales", account_id=tg_acc, status="running")
    wa_camp = create_campaign(conn, name="WA GCC", account_id=wa_acc, status="running")

    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, assigned_account_id, username, status, current_step, created_at, updated_at)
        VALUES (?, ?, ?, 'elena_pulse', 'pending', 0, ?, ?)
        """,
        (tg_camp["id"], lead_id, tg_acc, now, now),
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, assigned_account_id, phone, status, current_step, created_at, updated_at)
        VALUES (?, ?, ?, '+971509998877', 'in_progress', 1, ?, ?)
        """,
        (wa_camp["id"], lead_id, wa_acc, now, now),
    )
    conn.execute(
        """
        INSERT INTO warmbly_dispatches (campaign_id, lead_id, email, subject, body, status, created_at, updated_at)
        VALUES ('wb_1', ?, 'elena@pulsewear.io', 'Subj', 'SoftUGC body', 'enqueued', ?, ?)
        """,
        (lead_id, now, now),
    )
    conn.execute(
        """
        INSERT INTO x_dm_dispatches (account_id, lead_id, x_handle, dm_text, status, sent_date, created_at, updated_at)
        VALUES ('x1', ?, 'elena_pulse', 'SoftUGC dm', 'pending', ?, ?, ?)
        """,
        (lead_id, utc_today(), now, now),
    )
    enqueue_trojan_candidate(
        conn,
        {"lead_id": lead_id, "company": "PulseWear", "icp_score": 93, "contact_handle": "elena_pulse"},
    )
    conn.commit()

    res = record_calcom_booking(
        conn,
        {
            "triggerEvent": "BOOKING_CREATED",
            "payload": {
                "uid": "cal_booking_999",
                "title": "SoftUGC Discovery",
                "startTime": "2026-12-05T16:00:00Z",
                "metadata": {"lead_id": str(lead_id)},
            },
        },
    )
    assert res["ok"] is True
    assert res["status"] == "call_booked"
    assert res["global_stop_triggered"] is True
    assert res["global_stop"]["stopped_recipients"] == 2
    assert res["global_stop"]["stopped_email_rows"] == 1
    assert res["global_stop"]["stopped_x_rows"] == 1
    assert res["global_stop"]["stopped_trojan_rows"] == 1

    # Verify DB rows across ALL channels are halted
    pending_recs = conn.execute(
        "SELECT COUNT(*) FROM campaign_recipients WHERE lead_id = ? AND status IN ('pending', 'in_progress')",
        (lead_id,),
    ).fetchone()[0]
    assert pending_recs == 0
    assert conn.execute("SELECT status FROM warmbly_dispatches WHERE lead_id = ?", (lead_id,)).fetchone()[0] == "stopped"
    assert conn.execute("SELECT status FROM x_dm_dispatches WHERE lead_id = ?", (lead_id,)).fetchone()[0] == "stopped"
    assert conn.execute("SELECT status FROM trojan_demo_queue WHERE lead_id = ?", (lead_id,)).fetchone()[0] == "stopped"
    gcs_row = conn.execute(
        "SELECT source_channel, reason FROM global_channel_stops WHERE lead_id = ?", (lead_id,)
    ).fetchone()
    assert gcs_row is not None and gcs_row["source_channel"] == "calcom" and gcs_row["reason"] == "call_booked"

    # Subsequent Warmbly & X DM waves skip this lead
    stopped, _ = is_lead_globally_stopped(conn, lead_id=lead_id)
    assert stopped is True
    wb_res = enqueue_leads_to_warmbly(
        conn, [{"lead_id": lead_id, "email": "elena@pulsewear.io", "company": "PulseWear"}], campaign_id="wb_2", dry_run=True
    )
    assert wb_res["eligible_count"] == 0
    assert load_x_dm_candidates(conn, tmp_path / "empty_state", limit=20) == []

    # Idempotent retry does not duplicate global_channel_stops
    dup = record_calcom_booking(
        conn,
        {"triggerEvent": "BOOKING_CREATED", "payload": {"uid": "cal_booking_999", "metadata": {"lead_id": str(lead_id)}}},
    )
    assert dup["duplicate"] is True
    assert dup["global_stop_triggered"] is False
    assert conn.execute("SELECT COUNT(*) FROM global_channel_stops WHERE lead_id = ?", (lead_id,)).fetchone()[0] == 1
    conn.close()


def test_stop_status_sets_aligned_across_warmbly_and_x_dm(tmp_path: Path):
    assert _CLOSED_LEAD_STATUSES == STOP_LEAD_STATUSES
    assert _CLOSED_AIRTABLE_STATUSES == STOP_AIRTABLE_STATUSES
    for must_have in ("replied", "call_booked", "won", "lost", "dnc", "unsubscribed", "bounced"):
        assert must_have in STOP_LEAD_STATUSES

    conn = connect(tmp_path / "aligned_stops.db")
    init_db(conn)
    accounts = [{"id": "x1", "proxy_url": "http://u1:p1@198.51.100.1:8080"}]

    for idx, st in enumerate(("replied", "call_booked", "won", "lost", "dnc")):
        xh = f"h_{idx}_{st[:6]}"
        lid = _seed_lead(
            conn,
            name=f"Lead {st}",
            company=f"Co {st}",
            email=f"{st}_{idx}@brand.io",
            username=f"u_{st}_{idx}",
            status=st,
            segment="social_manual",
            manual_action_url=f"https://x.com/{xh}",
        )
        stopped, reason = is_lead_globally_stopped(conn, lead_id=lid)
        assert stopped is True, f"Expected status={st!r} to be globally stopped"
        assert st in reason

        wb = enqueue_leads_to_warmbly(
            conn,
            [{"lead_id": lid, "email": f"{st}_{idx}@brand.io", "company": f"Co {st}"}],
            campaign_id="wb_align",
            dry_run=True,
        )
        assert wb["eligible_count"] == 0

        xdm = run_x_dm_wave(
            conn,
            accounts,
            [{"lead_id": lid, "x_handle": xh, "company": f"Co {st}"}],
            dry_run=True,
        )
        assert xdm["planned"] == 0 and xdm["skipped_stopped"] == 1

    # Direct inline status/DNC dict without DB lead_id also blocked by run_x_dm_wave
    xdm_inline = run_x_dm_wave(
        conn,
        accounts,
        [
            {"x_handle": "inline_booked", "company": "BookedCo", "status": "call_booked"},
            {"x_handle": "inline_replied", "company": "RepliedCo", "status": "replied"},
            {"x_handle": "inline_dnc", "company": "DncCo", "dnc": True},
        ],
        dry_run=True,
    )
    assert xdm_inline["planned"] == 0
    assert xdm_inline["skipped_stopped"] == 3
    conn.close()


# ---------------------------------------------------------------------------
# 3. P0 #3 & #4 WhatsApp 463 Restart Persistence + US +1 Bypass + Fail-Closed CSW
# ---------------------------------------------------------------------------


def test_whatsapp_463_cooldown_persists_and_survives_gateway_restart(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    db_path = tmp_path / "wa_463_restart.db"
    conn = connect(db_path)
    init_db(conn)

    sess = make_real_whatsmeow_db(tmp_path / "wa_463_r.session", jid="971501234567:1@s.whatsapp.net")
    acc_id = _seed_account(conn, phone="+971501234567", provider="whatsapp", session_path=str(sess))

    base_factory, records = make_protocol_wa_client_factory(registered_phones={"+971559991122"})

    class _Err463Client(base_factory):
        async def send_message(self, to: str, message: str):
            raise RuntimeError("WhatsApp protocol Error 463: timelock")

    gw1 = WhatsAppGateway(client_factory=_Err463Client, db_path=db_path)
    with pytest.raises(WhatsAppProtocol463Error, match="463"):
        asyncio.run(gw1.send_message(str(sess), "+971559991122", "Touch 1", simulate_typing=False))
    asyncio.run(gw1.close_all())

    # Both account_cooldown_until:<id> and wa_cooldown_until:<id> persisted in kv_settings
    for key in (f"account_cooldown_until:{acc_id}", f"wa_cooldown_until:{acc_id}"):
        row = conn.execute("SELECT value FROM kv_settings WHERE key = ?", (key,)).fetchone()
        assert row is not None and float(row["value"]) > time.time()

    # Simulate FULL PROCESS RESTART with brand-new WhatsAppGateway instance (empty _pending!)
    gw2 = WhatsAppGateway(client_factory=base_factory, db_path=db_path)
    health_after_restart = asyncio.run(gw2.session_health(str(sess)))
    assert health_after_restart["health"] == "frozen"
    assert "463" in (health_after_restart["last_error"] or "")

    with pytest.raises(WhatsAppProtocol463Error):
        asyncio.run(gw2.send_message(str(sess), "+971559991122", "After restart", simulate_typing=False))
    assert records["sent_messages"] == []

    # Also survives when ONLY wa_cooldown_until:<id> is present in kv_settings
    conn.execute("DELETE FROM kv_settings WHERE key IN (?, ?)", (f"account_cooldown_until:{acc_id}", f"wa_account_cooldown:{acc_id}"))
    conn.commit()
    gw3 = WhatsAppGateway(client_factory=base_factory, db_path=db_path)
    assert asyncio.run(gw3.session_health(str(sess)))["health"] == "frozen"
    asyncio.run(gw2.close_all())
    asyncio.run(gw3.close_all())
    conn.close()


def test_whatsapp_us_plus1_blocks_international_exit_prefix_bypasses(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    monkeypatch.setenv("CRMTG_BLOCK_US_COLD_WA", "1")
    us_bypass_variants = (
        "+14155550199",
        "14155550199",
        "0014155550199",
        "00 1 415 555 0199",
        "00-1-212-555-0144",
        "+0014155550199",
        "+00 1 (415) 555-0199",
        "011 1 415 555 0199",
        "01114155550199",
        "+011 1 212 555 0144",
        "00 00 1 415 555 0199",
    )
    for raw in us_bypass_variants:
        blocked, reason = is_us_cold_wa_blocked(raw)
        assert blocked is True, f"US bypass MUST be blocked: {raw!r} (got {reason})"
        assert reason == "blocked_us_nanpa_meta_131049"

    for non_us in ("00 971 50 123 4567", "00 44 7700 900111", "011 44 7700 900111", "+971501234567"):
        blocked, _ = is_us_cold_wa_blocked(non_us)
        assert blocked is False, f"Non-US {non_us!r} must be allowed"

    # Gateway integration blocks bypass strings BEFORE check_numbers or send_message
    db_path = tmp_path / "wa_us_bypass.db"
    conn = connect(db_path)
    init_db(conn)
    sess = make_real_whatsmeow_db(tmp_path / "wa_uk2.session", jid="447700900111:1@s.whatsapp.net")
    _seed_account(conn, phone="+447700900111", provider="whatsapp", session_path=str(sess))
    factory, records = make_protocol_wa_client_factory(registered_phones={"+14155550199"})
    gw = WhatsAppGateway(client_factory=factory, db_path=db_path)

    for bypass_peer in ("00 1 415 555 0199", "+0014155550199", "011 1 415 555 0199"):
        with pytest.raises(GatewayError, match=r"131049|US/NANPA|\+1"):
            asyncio.run(gw.send_message(str(sess), bypass_peer, "Cold pitch", simulate_typing=False))
    assert records["checked_numbers"] == []
    assert records["sent_messages"] == []
    asyncio.run(gw.close_all())
    conn.close()


def test_whatsapp_csw_fails_closed_on_null_sent_at_and_cross_account(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    monkeypatch.setenv("CRMTG_BLOCK_US_COLD_WA", "1")
    db_path = tmp_path / "wa_csw_failclosed.db"
    conn = connect(db_path)
    init_db(conn)

    sess1 = make_real_whatsmeow_db(tmp_path / "wa_a1.session", jid="447700900101:1@s.whatsapp.net")
    sess2 = make_real_whatsmeow_db(tmp_path / "wa_a2.session", jid="447700900102:1@s.whatsapp.net")
    acc1 = _seed_account(conn, phone="+447700900101", provider="whatsapp", session_path=str(sess1))
    acc2 = _seed_account(conn, phone="+447700900102", provider="whatsapp", session_path=str(sess2))

    us_peer_id = 14155550199
    now = utc_now()
    # Dialog for acc1 with unparseable/empty sent_at inbound message
    dlg1 = int(
        conn.execute(
            "INSERT INTO dialogs (account_id, peer_id, peer_type, title, created_at, updated_at) VALUES (?, ?, 'user', 'US Lead', ?, ?)",
            (acc1, us_peer_id, now, now),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, 1001, 'in', 'bad ts', 'not-a-timestamp', ?, ?)",
        (dlg1, now, now),
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, 1002, 'in', 'empty ts', '', ?, ?)",
        (dlg1, now, now),
    )

    # Dialog for acc2 with a VALID fresh inbound message (within 24h CSW)
    dlg2 = int(
        conn.execute(
            "INSERT INTO dialogs (account_id, peer_id, peer_type, title, created_at, updated_at) VALUES (?, ?, 'user', 'US Lead', ?, ?)",
            (acc2, us_peer_id, now, now),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, 2001, 'in', 'Hey!', ?, ?, ?)",
        (dlg2, now, now, now),
    )
    conn.commit()

    factory, records = make_protocol_wa_client_factory(registered_phones={"+14155550199"})
    gw = WhatsAppGateway(client_factory=factory, db_path=db_path)

    # Add adversarial in-memory history entries: NULL sent_at, invalid sent_at, unscoped, and cross-account!
    gw.history[us_peer_id] = [
        {"direction": "in", "sent_at": None, "session_path": str(sess1)},
        {"direction": "in", "sent_at": "garbage-ts", "session_path": str(sess1)},
        {"direction": "in", "sent_at": now},  # unscoped -> MUST fail closed
        {"direction": "in", "sent_at": now, "session_path": str(sess2), "account_id": acc2},
    ]

    # acc1 MUST fail CLOSED (no valid same-account CSW)
    assert gw._has_active_inbound_csw(str(sess1), us_peer_id) is False
    with pytest.raises(GatewayError, match=r"131049|US/NANPA|\+1"):
        asyncio.run(gw.send_message(str(sess1), "+14155550199", "Cold pitch from acc1", simulate_typing=False))
    assert records["sent_messages"] == []

    # acc2 HAS valid own-account CSW within 24h -> allowed!
    assert gw._has_active_inbound_csw(str(sess2), us_peer_id) is True
    rec = asyncio.run(gw.send_message(str(sess2), "+14155550199", "Reply from acc2", simulate_typing=False))
    assert rec["external_message_id"]

    # Expired (>24h) inbound message on acc2 must NOT grant CSW
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%S")
    conn.execute("UPDATE messages SET sent_at = ? WHERE dialog_id = ?", (old_ts, dlg2))
    conn.commit()
    gw.history[us_peer_id] = [{"direction": "in", "sent_at": old_ts, "session_path": str(sess2)}]
    assert gw._has_active_inbound_csw(str(sess2), us_peer_id) is False

    asyncio.run(gw.close_all())
    conn.close()


# ---------------------------------------------------------------------------
# 4. P1 WAL Safety (BEGIN IMMEDIATE + retry on BUSY_SNAPSHOT + TOCTOU)
# ---------------------------------------------------------------------------


def test_wal_immediate_prevents_busy_snapshot_and_toctou_on_lease_and_failover(tmp_path: Path):
    db_file = tmp_path / "wal_safety.db"
    conn1 = connect(db_file)
    init_db(conn1)
    acc_dead = _seed_account(conn1, phone="+905550000001", provider="telegram", health="banned")
    acc_live = _seed_account(conn1, phone="+905550000002", provider="telegram", health="active", daily_limit=10)
    camp = create_campaign(conn1, name="WAL Failover Test", account_id=acc_live, status="running")
    conn1.execute(
        "UPDATE campaigns SET account_ids_json = ? WHERE id = ?",
        (json.dumps([acc_dead, acc_live]), camp["id"]),
    )
    now = utc_now()
    conn1.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, assigned_account_id, username, status, current_step, created_at, updated_at)
        VALUES (?, ?, 'wal_target', 'pending', 0, ?, ?)
        """,
        (camp["id"], acc_dead, now, now),
    )
    conn1.commit()

    # 1. Simulated SQLITE_BUSY_SNAPSHOT (517) triggers clean retry in run_wal_immediate
    attempts = {"n": 0}

    def _flaky_op() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            err = sqlite3.OperationalError("database is locked")
            err.sqlite_errorcode = 517
            raise err
        return "recovered"

    assert run_wal_immediate(conn1, _flaky_op) == "recovered"
    assert attempts["n"] == 3

    # 2. Concurrent single-session lease acquisition across two separate WAL connections:
    #    ZERO BUSY_SNAPSHOT crashes and EXACTLY ONE winner!
    conn2 = connect(db_file)
    barrier = threading.Barrier(2)
    outcomes: list[tuple[bool, str]] = []
    errors: list[Exception] = []

    def _worker(c: sqlite3.Connection, owner: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            res = acquire_single_session_lease(
                c,
                acc_live,
                owner_id=owner,
                proxy_url=f"socks5://{owner}:pw@198.51.100.1:1080",
            )
            outcomes.append(res)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_worker, args=(conn1, "host-A"))
    t2 = threading.Thread(target=_worker, args=(conn2, "host-B"))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert errors == [], f"Unexpected WAL concurrency errors: {errors}"
    assert len(outcomes) == 2
    winners = [o for o in outcomes if o[0] is True]
    losers = [o for o in outcomes if o[0] is False]
    assert len(winners) == 1
    assert len(losers) == 1
    assert "session_lease_conflict" in losers[0][1]

    assert release_single_session_lease(conn1, acc_live) is True

    # 3. failover_dead_account_pending & detect_and_cooldown_unread_drop run cleanly under BEGIN IMMEDIATE
    f_res = failover_dead_account_pending(conn1, acc_dead)
    assert f_res["ok"] is True
    assert f_res["reassigned"] == 1
    assert detect_and_cooldown_unread_drop(conn1) == []

    # 4. Bonus P2: non-Telegram company URL does not false-positive in is_private_human_tg_target
    ok_site, _ = is_private_human_tg_target({"username": "real_founder", "url": "https://company.io/s/pricing"})
    assert ok_site is True
    ok_tg_chan, _ = is_private_human_tg_target({"username": "real_founder", "url": "https://t.me/s/public_chan"})
    assert ok_tg_chan is False

    conn2.close()
    conn1.close()


# ---------------------------------------------------------------------------
# 5. P1 SSRF & URL Hardening
# ---------------------------------------------------------------------------


def test_warmbly_ssrf_blocks_file_ftp_and_quotes_campaign_id(monkeypatch):
    urlopen_called = {"called": False}

    def _forbid_urlopen(*args, **kwargs):
        urlopen_called["called"] = True
        raise AssertionError("urlopen must NEVER be called for non-HTTP(S) URLs!")

    monkeypatch.setattr("urllib.request.urlopen", _forbid_urlopen)

    for bad_url in ("file:///etc/passwd", "ftp://example.com/a", "gopher://127.0.0.1:6379/_INFO", "javascript:alert(1)"):
        with pytest.raises(ValueError, match="Unsupported Warmbly URL scheme"):
            _default_http_post(bad_url, {"a": 1}, {})
    assert urlopen_called["called"] is False

    # enqueue_leads_to_warmbly fails closed on file:// base_url
    res_bad = enqueue_leads_to_warmbly(
        None,
        [{"email": "a@b.io", "company": "GoodCo"}],
        campaign_id="camp1",
        dry_run=False,
        base_url="file:///etc/passwd",
        api_key="k",
    )
    assert res_bad["ok"] is False
    assert any("Unsupported Warmbly URL scheme" in e for e in res_bad["errors"])
    assert urlopen_called["called"] is False

    # Path parameter campaign_id is strictly percent-encoded
    captured_urls: list[str] = []

    def _capture_post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        captured_urls.append(url)
        return {"ok": True, "status_code": 200, "data": {"batch_id": "b1"}}

    res_q = enqueue_leads_to_warmbly(
        None,
        [{"email": "a@b.io", "company": "GoodCo"}],
        campaign_id="../../admin?x=1#frag",
        dry_run=False,
        base_url="http://127.0.0.1:3090",
        api_key="k",
        http_post_fn=_capture_post,
    )
    assert res_q["ok"] is True
    assert len(captured_urls) == 1
    assert captured_urls[0] == "http://127.0.0.1:3090/api/v1/campaigns/..%2F..%2Fadmin%3Fx%3D1%23frag/leads"


def test_dexscreener_and_rootdata_ssrf_and_path_quoting(tmp_path: Path, monkeypatch):
    def _forbid_req(*args, **kwargs):
        raise AssertionError("HTTP transport must NOT be called for non-HTTP(S) URLs!")

    monkeypatch.setattr(dexscreener_leads.requests, "get", _forbid_req)
    monkeypatch.setattr(rootdata_leads.requests, "get", _forbid_req)
    monkeypatch.setattr(rootdata_leads.requests, "post", _forbid_req)

    assert dexscreener_leads._http_get_json("file:///etc/passwd") == (0, None)
    assert dexscreener_leads._http_get_json("ftp://example.com/data") == (0, None)
    assert rootdata_leads._http_get_json("file:///etc/passwd") == (0, None)
    assert rootdata_leads._http_post_json("ftp://example.com/post", payload={"x": 1}) == (0, None)

    # DEXScreener dynamic chainId and tokenAddress quoting
    dex_urls: list[str] = []

    def _fake_dex_get(url: str, **kwargs):
        dex_urls.append(url)
        if "token-boosts/top" in url:
            return (
                200,
                [
                    {
                        "chainId": "solana/../evil?a=1",
                        "tokenAddress": "0xAAA/../../secret#frag",
                        "totalAmount": 500,
                    }
                ],
            )
        if "token-boosts/latest" in url:
            return (200, [])
        return (200, [])

    dexscreener_leads.collect_dexscreener_leads(
        output_path=tmp_path / "dex.jsonl",
        seen_path=tmp_path / "dex_seen.json",
        limit=5,
        http_get_fn=_fake_dex_get,
    )
    token_urls = [u for u in dex_urls if "/tokens/v1/" in u]
    assert len(token_urls) == 1
    parsed_dex = urlparse(token_urls[0])
    assert parsed_dex.query == ""
    assert parsed_dex.fragment == ""
    assert "solana%2F..%2Fevil%3Fa%3D1" in token_urls[0]
    assert "0xAAA%2F..%2F..%2Fsecret%23frag" in token_urls[0]

    # RootData / CoinGecko dynamic coin_id quoting
    cg_urls: list[str] = []

    def _fake_cg_get(url: str, **kwargs):
        cg_urls.append(url)
        if "search/trending" in url:
            return (200, {"coins": [{"item": {"id": "../../admin?k=1#z", "name": "ValidAI"}}]})
        return (200, {"id": "validai", "links": {"homepage": ["https://validai.io"]}})

    ok, _recs, _err = rootdata_leads.fetch_coingecko_trending(
        now_utc=datetime.now(timezone.utc),
        http_get_fn=_fake_cg_get,
    )
    assert ok is True
    detail_urls = [u for u in cg_urls if "/api/v3/coins/" in u]
    assert len(detail_urls) == 1
    assert "/api/v3/coins/..%2F..%2Fadmin%3Fk%3D1%23z?" in detail_urls[0]


# ---------------------------------------------------------------------------
# 6. P1 X DM Worker (proxy user:pass key + DB daily cap + auth_token check)
# ---------------------------------------------------------------------------


def test_x_dm_proxy_key_preserves_username_password_credentials():
    p1 = "http://nodemaven-sid-acc1:secretA@gate.nodemaven.com:8080"
    p2 = "http://nodemaven-sid-acc2:secretB@gate.nodemaven.com:8080"
    p1_dup = "http://nodemaven-sid-acc1:secretA@gate.nodemaven.com:8080"

    assert _proxy_identity_key(p1) != _proxy_identity_key(p2)
    assert _proxy_identity_key(p1) == _proxy_identity_key(p1_dup)
    assert "nodemaven-sid-acc1:secretA@" in _proxy_identity_key(p1)

    dry = run_x_dm_wave(
        None,
        [
            {"id": "x_a", "proxy_url": p1},
            {"id": "x_b", "proxy_url": p2},
            {"id": "x_a_dup", "proxy_url": p1_dup},
        ],
        [{"x_handle": "target_one", "company": "OneCo"}, {"x_handle": "target_two", "company": "TwoCo"}],
        dry_run=True,
    )
    assert dry["eligible_accounts"] == 2
    assert len(dry["skipped_accounts"]) == 1
    assert dry["skipped_accounts"][0]["account_id"] == "x_a_dup"
    assert dry["planned"] == 2

    # ct0-only cookie jar without auth_token MUST fail closed!
    with pytest.raises(Exception, match="auth_token"):
        send_x_dm_via_playwright(
            {"id": "x_ct0", "proxy_url": p1, "cookies": [{"name": "ct0", "value": "public_csrf_only"}]},
            {"x_handle": "someone"},
            "Hey — SoftUGC test",
        )


def test_x_dm_wave_enforces_persisted_db_daily_caps_per_account_and_wave(tmp_path: Path):
    conn = connect(tmp_path / "xdm_db_cap.db")
    init_db(conn)
    ensure_x_dm_tables(conn)
    today = utc_today()
    now = utc_now()

    # 1. Pre-seed 12 persisted sends today for x1 -> only 3 more allowed (cap=15)
    for i in range(12):
        conn.execute(
            """
            INSERT INTO x_dm_dispatches (account_id, x_handle, dm_text, status, sent_date, created_at, updated_at)
            VALUES ('x1', ?, 'prev', 'sent', ?, ?, ?)
            """,
            (f"prev_x1_{i}", today, now, now),
        )
    conn.commit()

    cands_10 = [{"x_handle": f"new_lead_{i}", "company": f"Co{i}"} for i in range(10)]
    res1 = run_x_dm_wave(
        conn,
        [{"id": "x1", "proxy_url": "http://u1:p1@gate.example:8080"}],
        cands_10,
        dry_run=False,
        send_fn=lambda a, c, t: {"ok": True, "delivered": True, "message_id": f"m_{c['x_handle']}"},
        sleep_fn=lambda _s: None,
    )
    assert res1["sent"] == 3
    assert res1["skipped_cap"] == 7

    # 2. Pre-seed 33 more sends across other accounts (12 + 3 + 33 = 48 total today -> only 2 left in 50/day wave cap!)
    for i in range(33):
        conn.execute(
            """
            INSERT INTO x_dm_dispatches (account_id, x_handle, dm_text, status, sent_date, created_at, updated_at)
            VALUES (?, ?, 'prev', 'sent', ?, ?, ?)
            """,
            (f"x_other_{i // 11}", f"other_lead_{i}", today, now, now),
        )
    conn.commit()

    # Brand-new account x_fresh (0 sent today) MUST be capped at 2 by persisted 50/day wave cap!
    cands_fresh = [{"x_handle": f"fresh_wave_{i}", "company": f"Fresh{i}"} for i in range(6)]
    res_wave_cap = run_x_dm_wave(
        conn,
        [{"id": "x_fresh", "proxy_url": "http://u_fresh:p@gate.example:8080"}],
        cands_fresh,
        dry_run=False,
        send_fn=lambda a, c, t: {"ok": True, "delivered": True, "message_id": f"m_{c['x_handle']}"},
        sleep_fn=lambda _s: None,
    )
    assert res_wave_cap["wave_sent_today_before"] == 48
    assert res_wave_cap["planned"] == 2
    assert res_wave_cap["sent"] == 2
    assert res_wave_cap["skipped_cap"] == 4

    # 3. Live mid-wave DB re-check stops sending if concurrent worker fills account cap during sleep!
    conn2 = connect(tmp_path / "xdm_midwave.db")
    init_db(conn2)
    ensure_x_dm_tables(conn2)
    injected = {"done": False}

    def _concurrent_writer_during_sleep(_s: float) -> None:
        if not injected["done"]:
            injected["done"] = True
            for k in range(14):
                conn2.execute(
                    """
                    INSERT INTO x_dm_dispatches (account_id, x_handle, dm_text, status, sent_date, created_at, updated_at)
                    VALUES ('x_race', ?, 'other', 'sent', ?, ?, ?)
                    """,
                    (f"conc_{k}", today, now, now),
                )
            conn2.commit()

    res_race = run_x_dm_wave(
        conn2,
        [{"id": "x_race", "proxy_url": "http://urace:p@gate.example:8080"}],
        [{"x_handle": f"race_target_{i}", "company": f"Race{i}"} for i in range(5)],
        dry_run=False,
        send_fn=lambda a, c, t: {"ok": True, "delivered": True, "message_id": f"mr_{c['x_handle']}"},
        sleep_fn=_concurrent_writer_during_sleep,
    )
    # 1 sent before first sleep + 14 injected during sleep = 15 -> remaining 4 skipped at live DB cap!
    assert res_race["sent"] == 1
    assert res_race["skipped_cap"] == 4
    conn2.close()
    conn.close()
