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
from leadgen import dexscreener_leads, rootdata_leads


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


# ---------------------------------------------------------------------------
# 2. P0 #2 Global Stop Sync (Cal.com call_booked)
# ---------------------------------------------------------------------------


def test_calcom_call_booked_triggers_global_stop_all_channels(tmp_path: Path):
    conn = connect(tmp_path / "calcom_global_stop.db")
    init_db(conn)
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
    tg_camp = create_campaign(conn, name="TG Whales", account_id=tg_acc, status="running")

    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, assigned_account_id, username, status, current_step, created_at, updated_at)
        VALUES (?, ?, ?, 'elena_pulse', 'pending', 0, ?, ?)
        """,
        (tg_camp["id"], lead_id, tg_acc, now, now),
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
    assert res["global_stop"]["stopped_recipients"] == 1

    # Verify DB rows are halted
    pending_recs = conn.execute(
        "SELECT COUNT(*) FROM campaign_recipients WHERE lead_id = ? AND status IN ('pending', 'in_progress')",
        (lead_id,),
    ).fetchone()[0]
    assert pending_recs == 0
    gcs_row = conn.execute(
        "SELECT source_channel, reason FROM global_channel_stops WHERE lead_id = ?", (lead_id,)
    ).fetchone()
    assert gcs_row is not None and gcs_row["source_channel"] == "calcom" and gcs_row["reason"] == "call_booked"

    # Idempotent retry does not duplicate global_channel_stops
    dup = record_calcom_booking(
        conn,
        {"triggerEvent": "BOOKING_CREATED", "payload": {"uid": "cal_booking_999", "metadata": {"lead_id": str(lead_id)}}},
    )
    assert dup["duplicate"] is True
    assert dup["global_stop_triggered"] is False
    assert conn.execute("SELECT COUNT(*) FROM global_channel_stops WHERE lead_id = ?", (lead_id,)).fetchone()[0] == 1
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
