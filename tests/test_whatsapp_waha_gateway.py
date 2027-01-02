"""Tests for self-hosted WAHA (GOWS) WhatsApp gateway, 1x cache, anti-ban guards, and webhook."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.accounts import confirm_login, start_login
from app.db import connect, get_wa_number_cache, init_db
from app.telegram_gateway import GatewayError
from app.main import create_app
from app.outreach import create_campaign, run_campaign_batch
from app.whatsapp_gateway import (
    WahaWhatsAppGateway,
    WhatsAppProtocol463Error,
    check_wa_reply_ratio_breaker,
    evaluate_wa_cold_send_guard,
    has_forbidden_step1_link,
    is_us_cold_wa_blocked,
    is_wa_error_463,
    is_within_wa_local_window,
    wa_warmup_daily_cap,
)

# Minimal valid PNG header + IHDR + IEND (>100 bytes when padded with ancillary tEXt chunk)
_FAKE_PNG_BODY = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x80tEXtWAHA-TEST\x00" + (b"Q" * 118) + b"\x00\x00\x00\x00"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _seed_wa_account(
    conn,
    *,
    phone: str = "+447700900123",
    session_path: str = "data/sessions/wa_1.session",
    status: str = "connected",
    health: str = "active",
    daily_limit: int = 20,
    sent_today: int = 0,
    sent_date: str | None = None,
    created_at: str | None = None,
) -> int:
    ts = created_at or (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, health, provider, daily_limit,
            sent_today, sent_date, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'whatsapp', ?, ?, ?, ?, ?)
        """,
        (phone, session_path, status, health, daily_limit, sent_today, sent_date, ts, ts),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_check_exists_uses_eternal_sqlite_cache(tmp_path: Path):
    conn = connect(tmp_path / "wa_cache.db")
    init_db(conn)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/api/contacts/check-exists":
            return httpx.Response(
                200,
                json={"numberExists": True, "chatId": "447700900123@c.us"},
            )
        return httpx.Response(404, json={"error": "not found"})

    async def _run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = WahaWhatsAppGateway("http://127.0.0.1:3088", api_key="test-key", client=client)
        try:
            first = await gw.check_exists("data/sessions/wa_1.session", "+44 7700 900 123", conn=conn)
            second = await gw.check_exists("data/sessions/wa_1.session", "+447700900123", conn=conn)
        finally:
            await client.aclose()
        return first, second

    first, second = asyncio.run(_run())
    assert len(calls) == 1
    assert first["exists_on_wa"] is True
    assert first["cached"] is False
    assert first["wa_jid"] == "447700900123@c.us"
    assert second["exists_on_wa"] is True
    assert second["cached"] is True
    assert second["phone_e164"] == "+447700900123"
    cached_row = get_wa_number_cache(conn, "+447700900123")
    assert cached_row is not None and cached_row["exists_on_wa"] is True
    conn.close()


def test_antiban_guards_block_us_cold_links_night_warmup_and_low_reply_ratio(tmp_path: Path):
    conn = connect(tmp_path / "wa_guards.db")
    init_db(conn)
    now_dt = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)

    # 1. US +1 blocked on cold Step 1, allowed only with inbound CSW
    assert is_us_cold_wa_blocked("+14155550199") is True
    assert is_us_cold_wa_blocked("+14155550199", has_inbound_csw=True) is False
    assert is_us_cold_wa_blocked("+447700900123") is False

    # 2. Step 1 links and bare domains blocked
    assert has_forbidden_step1_link("Check https://softugc.com") is True
    assert has_forbidden_step1_link("See softugc.com for details") is True
    assert has_forbidden_step1_link("Try bit.ly/abc") is True
    assert has_forbidden_step1_link("Hey Sarah, quick video idea for GlowLabs?") is False

    # 3. Warmup ladder (fail-closed on missing created_at)
    assert wa_warmup_daily_cap(None, now_dt=now_dt) == (1, 0)
    assert wa_warmup_daily_cap((now_dt - timedelta(days=1)).isoformat(), now_dt=now_dt) == (2, 0)
    assert wa_warmup_daily_cap((now_dt - timedelta(days=4)).isoformat(), now_dt=now_dt) == (5, 8)
    assert wa_warmup_daily_cap((now_dt - timedelta(days=8)).isoformat(), now_dt=now_dt) == (9, 18)
    assert wa_warmup_daily_cap((now_dt - timedelta(days=12)).isoformat(), now_dt=now_dt) == (13, 25)
    assert wa_warmup_daily_cap((now_dt - timedelta(days=20)).isoformat(), now_dt=now_dt, configured_limit=30) == (21, 30)

    # 4. Local business hours window (09:00-17:59)
    ok_uk, hr_uk = is_within_wa_local_window("+447700900123", now_dt=now_dt)
    assert ok_uk is True and hr_uk == 11
    ok_night, hr_night = is_within_wa_local_window(
        "+447700900123",
        now_dt=datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc),
    )
    assert ok_night is False and hr_night == 23

    # 5. Reply-ratio circuit breaker (<10% across >=15 unique dialogs in 7d)
    acc_id = _seed_wa_account(conn, created_at=(now_dt - timedelta(days=5)).isoformat())
    sent_iso = (now_dt - timedelta(days=1)).isoformat()
    for i in range(15):
        cur_d = conn.execute(
            """
            INSERT INTO dialogs (account_id, peer_type, peer_id, phone, title, provider, created_at, updated_at)
            VALUES (?, 'user', ?, ?, ?, 'whatsapp', ?, ?)
            """,
            (acc_id, 447700000000 + i, f"+4477000000{i:02d}", f"Lead {i}", sent_iso, sent_iso),
        )
        dlg_id = int(cur_d.lastrowid)
        conn.execute(
            """
            INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
            VALUES (?, ?, 'out', 'Quick idea?', ?, ?, ?)
            """,
            (dlg_id, 100 + i, sent_iso, sent_iso, sent_iso),
        )
        if i == 0:
            # Only 1/15 replied = 6.7% < 10%
            conn.execute(
                """
                INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
                VALUES (?, ?, 'in', 'Tell me more', ?, ?, ?)
                """,
                (dlg_id, 200 + i, sent_iso, sent_iso, sent_iso),
            )
    conn.commit()
    tripped, stats = check_wa_reply_ratio_breaker(conn, acc_id, now_dt=now_dt)
    assert tripped is True
    assert stats["cold_sent"] == 15 and stats["replied"] == 1

    acc_row = {
        "id": acc_id,
        "daily_limit": 20,
        "sent_today": 1,
        "sent_date": "2026-12-21",
        "created_at": (now_dt - timedelta(days=5)).isoformat(),
    }
    ok_breaker, reason_breaker = evaluate_wa_cold_send_guard(
        conn, acc_row, "+447700900123", "Hey Sarah, quick idea?", now_dt=now_dt
    )
    assert ok_breaker is False and "reply_ratio_breaker" in reason_breaker

    # Fresh warmed account without breaker trip passes cleanly on Day 5 at 11:00 UTC
    fresh_acc_id = _seed_wa_account(
        conn,
        phone="+447700900124",
        session_path="data/sessions/wa_2.session",
        created_at=(now_dt - timedelta(days=5)).isoformat(),
    )
    fresh_row = {
        "id": fresh_acc_id,
        "daily_limit": 20,
        "sent_today": 0,
        "sent_date": "2026-12-21",
        "created_at": (now_dt - timedelta(days=5)).isoformat(),
    }
    ok_fresh, reason_fresh = evaluate_wa_cold_send_guard(
        conn, fresh_row, "+447700900123", "Hey Sarah, quick idea for GlowLabs?", now_dt=now_dt
    )
    assert ok_fresh is True and reason_fresh == "ok"
    conn.close()


def test_send_message_typing_sequence_and_463_cooldown(tmp_path: Path):
    conn = connect(tmp_path / "wa_send.db")
    init_db(conn)
    acc_id = _seed_wa_account(conn)
    seq: list[tuple[str, str]] = []
    sleeps: list[float] = []
    mode = {"fail_463": False}

    async def fake_sleep(delay: float):
        sleeps.append(delay)
        seq.append(("SLEEP", f"{delay:.2f}"))

    def handler(request: httpx.Request) -> httpx.Response:
        seq.append((request.method, request.url.path))
        if request.url.path == "/api/sendText" and mode["fail_463"]:
            return httpx.Response(429, text="rate-overlimit 463")
        if request.url.path == "/api/sendText":
            return httpx.Response(200, json={"id": "true_447700900123@c.us_ABC123"})
        return httpx.Response(200, json={"ok": True})

    async def _run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = WahaWhatsAppGateway(
            "http://127.0.0.1:3088",
            api_key="test-key",
            client=client,
            sleep_fn=fake_sleep,
        )
        try:
            res = await gw.send_message("data/sessions/wa_1.session", "+447700900123", "Hey Sarah")
            assert res["wa_message_id"] == "true_447700900123@c.us_ABC123"
            assert [s[1] for s in seq[:4]] == [
                "/api/startTyping",
                seq[1][1],
                "/api/stopTyping",
                "/api/sendText",
            ]
            assert 3.0 <= sleeps[0] <= 7.0

            mode["fail_463"] = True
            with pytest.raises(WhatsAppProtocol463Error):
                await gw.send_message(
                    "data/sessions/wa_1.session",
                    "+447700900123",
                    "Second try",
                    account_row={"id": acc_id},
                    conn=conn,
                )
        finally:
            await client.aclose()

    asyncio.run(_run())
    assert is_wa_error_463("HTTP 463 rate-overlimit") is True
    last_err = conn.execute("SELECT last_error FROM accounts WHERE id = ?", (acc_id,)).fetchone()[0]
    assert last_err and "429" in last_err
    kv = conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?",
        (f"account_cooldown_until:{acc_id}",),
    ).fetchone()
    assert kv is not None and kv[0]
    conn.close()


def test_qr_login_and_confirm_code_real_waha_bytes(tmp_path: Path):
    conn = connect(tmp_path / "wa_qr.db")
    init_db(conn)
    state = {"status": "SCAN_QR_CODE", "me": None}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/sessions":
            return httpx.Response(201, json={"name": "wa_1", "status": state["status"]})
        if request.method == "GET" and request.url.path.startswith("/api/sessions/"):
            return httpx.Response(200, json={"name": "wa_1", "status": state["status"], "me": state["me"]})
        if request.method == "GET" and request.url.path.endswith("/auth/qr"):
            return httpx.Response(200, content=_FAKE_PNG_BODY, headers={"content-type": "image/png"})
        return httpx.Response(404, json={"error": "not found"})

    async def fake_sleep(_delay: float):
        return None

    async def _run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = WahaWhatsAppGateway(
            "http://127.0.0.1:3088",
            api_key="test-key",
            client=client,
            sleep_fn=fake_sleep,
        )
        try:
            started = await start_login(
                conn,
                "",
                gw,
                provider="whatsapp",
                auth_mode="qr",
            )
            assert started["status"] == "pending_code"
            assert started["qr_code"].startswith("data:image/png;base64,")

            with pytest.raises(GatewayError):
                await confirm_login(conn, started["id"], "scanned", gw)

            state["status"] = "WORKING"
            state["me"] = {"id": "447700900555@c.us", "pushName": "Tim UK"}
            confirmed = await confirm_login(conn, started["id"], "scanned", gw)
            assert confirmed["status"] == "connected"

            row = conn.execute(
                "SELECT status, health, wa_jid, phone FROM accounts WHERE id = ?",
                (started["id"],),
            ).fetchone()
            assert row[0] == "connected"
            assert row[1] == "active"
            assert row[2] == "447700900555@c.us"
            assert row[3] == "+447700900555"
        finally:
            await client.aclose()

    asyncio.run(_run())
    conn.close()


def test_waha_webhook_auth_and_inbox_ingestion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WAHA_WEBHOOK_SECRET", "s3cr3t-waha-hook")
    conn = connect(tmp_path / "wa_hook.db")
    init_db(conn)
    acc_id = _seed_wa_account(conn, session_path="data/sessions/wa_hook1.session")

    app = create_app(conn=conn)
    client = TestClient(app)

    payload = {
        "event": "message",
        "session": "wa_hook1",
        "payload": {
            "id": "false_447700900777@c.us_MSG001",
            "from": "447700900777@c.us",
            "fromMe": False,
            "body": "Hey, yes send over the 3 samples",
            "timestamp": 1766314800,
            "notifyName": "Alex Founder",
        },
    }

    r_missing = client.post("/api/webhooks/waha", json=payload)
    assert r_missing.status_code == 401

    r_bad = client.post(
        "/api/webhooks/waha",
        content=json.dumps(payload),
        headers={"X-Waha-Webhook-Secret": "wrong", "Content-Type": "application/json"},
    )
    assert r_bad.status_code == 401

    r_ok = client.post(
        "/api/webhooks/waha",
        content=json.dumps(payload),
        headers={"X-Waha-Webhook-Secret": "s3cr3t-waha-hook", "Content-Type": "application/json"},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["ok"] is True
    assert body["account_id"] == acc_id

    dlg = conn.execute(
        "SELECT id, phone, last_message_preview FROM dialogs WHERE account_id = ?",
        (acc_id,),
    ).fetchone()
    assert dlg is not None
    assert dlg[1] == "+447700900777"
    assert "3 samples" in dlg[2]
    conn.close()


def test_outreach_step1_wa_guard_allows_warmed_uk_and_blocks_us_or_day1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    fixed_now = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.outreach.utc_today", lambda: "2026-12-21")
    monkeypatch.setattr("app.outreach.utc_now", lambda: fixed_now.isoformat())

    conn = connect(tmp_path / "wa_outreach.db")
    init_db(conn)
    sent_calls: list[dict[str, Any]] = []

    class FakeWaGateway:
        async def send_message(
            self,
            session_path: str,
            peer_target: str | int,
            text: str,
            *,
            is_cold_step1: bool = False,
            account_row: dict[str, Any] | None = None,
            conn=None,
        ):
            sent_calls.append(
                {
                    "session_path": session_path,
                    "peer_target": str(peer_target),
                    "text": text,
                    "is_cold_step1": is_cold_step1,
                }
            )
            return {"telegram_message_id": 5000 + len(sent_calls), "sent_at": fixed_now.isoformat()}

    try:
        uk_warm_acc = _seed_wa_account(
            conn,
            phone="+447700900201",
            session_path="data/sessions/wa_warm.session",
            daily_limit=20,
            created_at=(fixed_now - timedelta(days=5)).isoformat(),
        )
        day1_acc = _seed_wa_account(
            conn,
            phone="+447700900202",
            session_path="data/sessions/wa_day1.session",
            daily_limit=20,
            created_at=(fixed_now - timedelta(hours=6)).isoformat(),
        )

        # Warmed UK account: US +1 must be blocked, UK +44 without links must be sent
        camp_warm = create_campaign(
            conn,
            name="UK WA Warmed",
            account_ids=[uk_warm_acc],
            daily_limit=20,
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "Hey {name}, quick video idea for {company}?"},
            ],
        )
        conn.execute(
            """
            INSERT INTO campaign_recipients (campaign_id, phone, name, company, status, current_step, created_at, updated_at)
            VALUES (?, '+14155550199', 'Sam US', 'AcmeUS', 'pending', 0, ?, ?)
            """,
            (camp_warm["id"], fixed_now.isoformat(), fixed_now.isoformat()),
        )
        conn.execute(
            """
            INSERT INTO campaign_recipients (campaign_id, phone, name, company, status, current_step, created_at, updated_at)
            VALUES (?, '+447700900888', 'Maya UK', 'GlowUK', 'pending', 0, ?, ?)
            """,
            (camp_warm["id"], fixed_now.isoformat(), fixed_now.isoformat()),
        )

        # Day 1 account: even UK +44 must be blocked
        camp_day1 = create_campaign(
            conn,
            name="UK WA Day1",
            account_ids=[day1_acc],
            daily_limit=20,
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "Hey {name}, quick video idea for {company}?"},
            ],
        )
        conn.execute(
            """
            INSERT INTO campaign_recipients (campaign_id, phone, name, company, status, current_step, created_at, updated_at)
            VALUES (?, '+447700900889', 'Leo UK', 'FreshUK', 'pending', 0, ?, ?)
            """,
            (camp_day1["id"], fixed_now.isoformat(), fixed_now.isoformat()),
        )
        conn.commit()

        gw = FakeWaGateway()
        res_warm = asyncio.run(run_campaign_batch(conn, camp_warm["id"], gateway=None, wa_gateway=gw, now_dt=fixed_now))
        res_day1 = asyncio.run(run_campaign_batch(conn, camp_day1["id"], gateway=None, wa_gateway=gw, now_dt=fixed_now))

        assert len(sent_calls) == 1, f"res_warm={res_warm} res_day1={res_day1}"
        assert "447700900888" in sent_calls[0]["peer_target"]
        assert sent_calls[0]["is_cold_step1"] is True
    finally:
        conn.close()


def test_send_message_seeds_proxy_from_account_row_and_blocks_missing():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path in ("/api/startTyping", "/api/stopTyping"):
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/api/sendText":
            return httpx.Response(200, json={"id": "true_447700900555@c.us_ABC1"})
        return httpx.Response(404, json={"error": "not found"})

    async def _noop_sleep(_s: float) -> None:
        return None

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            gw = WahaWhatsAppGateway(
                base_url="http://127.0.0.1:3088",
                require_proxy=True,
                client=client,
                sleep_fn=_noop_sleep,
            )
            # Without proxy in memory or account_row -> blocked
            with pytest.raises(GatewayError, match="прокси"):
                await gw.send_message(
                    "data/sessions/wa_noproxy.session",
                    "+447700900555",
                    "Hi",
                    account_row={"id": 1, "proxy_url": ""},
                )
            assert calls == []

            # Empty in-memory _proxies (simulates restart), proxy seeded from account_row
            res = await gw.send_message(
                "data/sessions/wa_restart.session",
                "+447700900555",
                "Hi there",
                account_row={"id": 2, "proxy_url": "socks5://u:p@1.2.3.4:1080"},
            )
            assert res["telegram_message_id"] > 0
            assert "POST /api/sendText" in calls

    asyncio.run(_run())


def test_fetch_messages_and_delete_session_and_main_proxy_seeding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app.main import _resolve_app_gateway

    requests_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/wa_hist1/chats/447700900777@c.us/messages":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "false_447700900777@c.us_M2",
                        "fromMe": False,
                        "body": "Yes send examples",
                        "timestamp": 1766314860,
                    },
                    {
                        "id": "true_447700900777@c.us_M1",
                        "fromMe": True,
                        "body": "Hey Alex quick idea",
                        "timestamp": 1766314800,
                    },
                    {
                        "id": "false_447700900777@c.us_EMPTY",
                        "fromMe": False,
                        "body": "   ",
                        "timestamp": 1766314830,
                    },
                ],
            )
        if request.url.path == "/api/sessions/wa_hist1" and request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404, json={"error": "not found"})

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            gw = WahaWhatsAppGateway(
                base_url="http://127.0.0.1:3088",
                client=client,
            )
            msgs = await gw.fetch_messages("data/sessions/wa_hist1.session", 447700900777, limit=25)
            assert len(msgs) == 2
            assert msgs[0]["direction"] == "out"
            assert msgs[0]["text"] == "Hey Alex quick idea"
            assert msgs[1]["direction"] == "in"
            assert msgs[1]["text"] == "Yes send examples"
            assert all(isinstance(m["telegram_message_id"], int) for m in msgs)

            gw.set_proxy("data/sessions/wa_hist1.session", "socks5://u:p@1.2.3.4:1080")
            await gw.delete_session("data/sessions/wa_hist1.session")
            assert "DELETE /api/sessions/wa_hist1" in requests_seen
            assert "wa_hist1" not in gw._proxies

    asyncio.run(_run())

    # Verify _resolve_app_gateway seeds WhatsApp account proxies from DB on lazy init
    monkeypatch.setenv("WAHA_BASE_URL", "http://127.0.0.1:3088")
    conn = connect(tmp_path / "wa_seed.db")
    init_db(conn)
    _seed_wa_account(conn, phone="+447700900301", session_path="data/sessions/wa_seed_ok.session")
    conn.execute(
        "UPDATE accounts SET proxy_url = ? WHERE session_path = ?",
        ("socks5://user:pass@10.20.30.40:1080", "data/sessions/wa_seed_ok.session"),
    )
    _seed_wa_account(conn, phone="+447700900302", session_path="data/sessions/wa_seed_auto.session")
    conn.execute(
        "UPDATE accounts SET proxy_url = 'auto' WHERE session_path = ?",
        ("data/sessions/wa_seed_auto.session",),
    )
    conn.commit()
    app = create_app(conn=conn)
    seeded_gw = _resolve_app_gateway(app, "whatsapp")
    assert seeded_gw is not None
    assert seeded_gw._proxies.get("wa_seed_ok") == "socks5://user:pass@10.20.30.40:1080"
    assert "wa_seed_auto" not in seeded_gw._proxies
    conn.close()


def test_whatsapp_qr_tab_wired_in_html_and_js():
    root = Path(__file__).resolve().parents[1]
    html = (root / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    js = (root / "app" / "static" / "app.js").read_text(encoding="utf-8")
    for token in (
        'id="auth-tab-btn-whatsapp"',
        'id="auth-pane-whatsapp"',
        'id="wa-login-form"',
        'id="wa-phone-input"',
        'id="wa-proxy-input"',
        'id="wa-qr-img"',
        'id="wa-confirm-btn"',
    ):
        assert token in html, f"missing {token} in index.html"
    for token in (
        'querySelector("#auth-tab-btn-whatsapp")',
        'querySelector("#wa-login-form")',
        'querySelector("#wa-confirm-btn")',
        'startsWith("data:image/png;base64,")',
        'provider: "whatsapp"',
    ):
        assert token in js, f"missing {token} in app.js"
