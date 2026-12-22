from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

from fastapi.testclient import TestClient

import app.crm_auth as app_crm_auth
import app.db as app_db
import app.inbox as app_inbox
from app.analytics import get_analytics_summary, get_leadgen_daily_analytics
from app.inbox import _inbox_cache_sig
from app.db import (
    _ensure_column,
    clean_tg_username,
    clean_tg_username_lookup,
    connect,
    get_table_columns,
    get_thread_readonly_conn,
    init_db,
    utc_now,
    utc_today,
)
from app.main import create_app
from app.outreach import (
    _build_recipient_dialogs_index,
    _dialog_has_client_reply,
    _dialog_is_unread_awaiting_reply,
    _sync_campaign_replies,
)
from tests.fake_gateway import FakeGateway


def test_clean_tg_username_fastpath_parity() -> None:
    cases = [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("alex_ugc", "alex_ugc"),
        ("@alex_ugc", "alex_ugc"),
        ("  @@@Alex_UGC  ", "Alex_UGC"),
        ("https://t.me/softugc_bot?start=ref", "softugc_bot"),
        ("http://www.telegram.me/@creator_handle#bio", "creator_handle"),
        ("t.me/channel_name/123", "channel_name"),
    ]
    for raw, expected in cases:
        assert clean_tg_username(raw) == expected
        assert clean_tg_username_lookup(raw) == expected.lower()


def test_sqlite_perf_pragmas_and_thread_readonly_pool_rotation(tmp_path: Path) -> None:
    db_file = tmp_path / "perf check db.db"
    conn = connect(db_file)
    try:
        init_db(conn)
        cache_sz = conn.execute("PRAGMA cache_size").fetchone()[0]
        mmap_sz = conn.execute("PRAGMA mmap_size").fetchone()[0]
        temp_st = conn.execute("PRAGMA temp_store").fetchone()[0]
        assert int(cache_sz) <= -65536
        assert int(mmap_sz) >= 0
        assert int(temp_st) == 2

        cols_first = get_table_columns(conn, "leads")
        cols_second = get_table_columns(conn, "leads")
        assert "status" in cols_first
        assert cols_first is cols_second

        conn.execute(
            "INSERT INTO leads (name, username, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("Alex", "alex_perf", "new", utc_now(), utc_now()),
        )
        conn.commit()

        ro = get_thread_readonly_conn(db_file)
        assert getattr(ro, "_is_readonly_conn", False) is True
        row = ro.execute("SELECT name FROM leads WHERE username = 'alex_perf'").fetchone()
        assert row is not None and row["name"] == "Alex"
        try:
            ro.execute("DELETE FROM leads")
            raise AssertionError("Expected read-only connection to reject writes")
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()

    # Replace DB file inode (+ remove stale WAL sidecar from deleted inode) and confirm pool reopens cleanly.
    db_file_2 = tmp_path / "replacement.db"
    conn2 = connect(db_file_2)
    try:
        init_db(conn2)
        conn2.execute(
            "INSERT INTO leads (name, username, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("Beta", "beta_perf", "talking", utc_now(), utc_now()),
        )
        conn2.commit()
    finally:
        conn2.close()
    Path(f"{db_file}-wal").unlink(missing_ok=True)
    Path(f"{db_file}-shm").unlink(missing_ok=True)
    db_file_2.replace(db_file)

    ro_rotated = get_thread_readonly_conn(db_file)
    assert ro_rotated is not ro
    row_new = ro_rotated.execute("SELECT name FROM leads WHERE username = 'beta_perf'").fetchone()
    assert row_new is not None and row_new["name"] == "Beta"


def test_inbox_and_leads_compact_mode_and_immutable_static_headers(tmp_path: Path) -> None:
    db_file = tmp_path / "compact_api.db"
    conn = connect(db_file)
    init_db(conn)
    now = utc_now()
    cur_acc = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
            created_at, updated_at, health, provider
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("+79001110001", "data/sessions/demo_acc1.session", "connected", 101, "acc_one", "Acc 1", now, now, "active", "telegram"),
    )
    acc_id = int(cur_acc.lastrowid)
    long_note = "N" * 400
    cur_lead = conn.execute(
        """
        INSERT INTO leads (
            account_id, telegram_user_id, username, name, company, status, note, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (acc_id, 7701, "founder_compact", "Founder", "CompactCo", "talking", long_note, now, now),
    )
    lead_id = int(cur_lead.lastrowid)
    conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_id, username, title, peer_type, lead_id, unread_count,
            last_message_at, last_message_preview, last_from_peer, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'user', ?, 1, ?, 'Hello there', 1, ?, ?)
        """,
        (acc_id, 7701, "founder_compact", "Founder", lead_id, now, now, now),
    )
    conn.commit()

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        r_full_inbox = client.get("/api/inbox", params={"crm_only": 1, "with_counts": 1})
        assert r_full_inbox.status_code == 200
        full_inbox = r_full_inbox.json()
        assert full_inbox["items"] == full_inbox["dialogs"]

        r_compact_inbox = client.get(
            "/api/inbox", params={"crm_only": 1, "with_counts": 1, "compact": 1}
        )
        assert r_compact_inbox.status_code == 200
        compact_inbox = r_compact_inbox.json()
        assert len(compact_inbox["dialogs"]) == 1
        assert "items" not in compact_inbox

        r_full_leads = client.get("/api/leads")
        assert r_full_leads.status_code == 200
        assert len(r_full_leads.json()[0]["note"]) == 400

        r_compact_leads = client.get("/api/leads", params={"compact": 1})
        assert r_compact_leads.status_code == 200
        compact_leads = r_compact_leads.json()
        assert len(compact_leads) == 1
        assert len(compact_leads[0]["note"]) == 240
        assert compact_leads[0]["company"] == "CompactCo"

        r_css = client.get("/static/app.css", params={"v": "deadbeef"})
        assert r_css.status_code == 200
        assert r_css.headers.get("cache-control") == "public, max-age=31536000, immutable"

        r_tok = client.get("/design/tokens.css", params={"v": "deadbeef"})
        assert r_tok.status_code == 200
        assert r_tok.headers.get("cache-control") == "public, max-age=31536000, immutable"

        r_sw = client.get("/sw-inbox.js")
        assert r_sw.status_code == 200
        assert "no-cache" in (r_sw.headers.get("cache-control") or "")


def test_inbox_events_sse_validates_missing_account_and_streams_snapshot(tmp_path: Path) -> None:
    conn = connect(tmp_path / "sse_perf.db")
    init_db(conn)
    gw = FakeGateway(code="11111")
    app = create_app(conn=conn, gateway=gw)

    with TestClient(app) as client:
        r_missing = client.get("/api/inbox/events", params={"account_id": 999999})
        assert r_missing.status_code == 404

    async def _run_sse() -> None:
        now = utc_now()
        cur = conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("+79001110002", "data/sessions/demo_sse.session", "connected", 202, "acc_sse", "Acc SSE", now, now, "active", "telegram"),
        )
        acc_id = int(cur.lastrowid)
        conn.commit()
        chunks: list[bytes] = []
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/inbox/events",
            "raw_path": b"/api/inbox/events",
            "query_string": f"account_id={acc_id}&crm_only=1".encode(),
            "headers": [],
            "client": ("127.0.0.1", 123),
            "server": ("test", 80),
        }

        async def receive():
            await asyncio.Future()

        async def send(msg):
            if msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        task = asyncio.create_task(app(scope, receive, send))
        try:
            blob = b""
            for _ in range(100):
                blob = b"".join(chunks)
                if b"event: meta" in blob and b"event: snapshot" in blob:
                    break
                await asyncio.sleep(0.01)
            assert b"event: live" in blob
            assert b"event: snapshot" in blob
            assert b"event: meta" in blob
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(_run_sse())


def test_sync_campaign_replies_with_preloaded_dialogs_index(tmp_path: Path) -> None:
    conn = connect(tmp_path / "sync_idx.db")
    init_db(conn)
    now = utc_now()
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("+79001110003", "data/sessions/demo_sync.session", "connected", 303, "acc_sync", "Acc Sync", now, now, "active", "telegram"),
        ).lastrowid
    )
    lead_id = int(
        conn.execute(
            "INSERT INTO leads (account_id, telegram_user_id, username, name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (acc_id, 8801, "reply_lead", "Reply Lead", "talking", now, now),
        ).lastrowid
    )
    dlg_id = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_id, username, title, peer_type, lead_id, unread_count,
                last_message_at, last_message_preview, last_from_peer, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'user', ?, 2, ?, 'Yes interested', 1, ?, ?)
            """,
            (acc_id, 8801, "reply_lead", "Reply Lead", lead_id, "2026-12-16T12:00:00", "2026-12-16T12:00:00", "2026-12-16T12:00:00"),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, ?, 'out', 'Hey pitch', ?, ?, ?)",
        (dlg_id, 1001, "2026-12-16T10:00:00", "2026-12-16T10:00:00", "2026-12-16T10:00:00"),
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, ?, 'in', 'Yes interested', ?, ?, ?)",
        (dlg_id, 1002, "2026-12-16T12:00:00", "2026-12-16T12:00:00", "2026-12-16T12:00:00"),
    )
    camp_id = int(
        conn.execute(
            "INSERT INTO campaigns (name, account_id, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("SoftUGC Perf Camp", acc_id, "running", now, now),
        ).lastrowid
    )
    rec_id = int(
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, telegram_user_id, username, assigned_account_id,
                sent_account_id, status, current_step, last_sent_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'in_progress', 1, ?, ?, ?)
            """,
            (camp_id, lead_id, 8801, "reply_lead", acc_id, acc_id, "2026-12-16T10:00:00", now, now),
        ).lastrowid
    )
    conn.commit()

    idx = _build_recipient_dialogs_index(conn)
    assert "msgs_by_dlg" in idx and dlg_id in idx["msgs_by_dlg"]
    assert "in_msgs_by_dlg" in idx and dlg_id in idx["in_msgs_by_dlg"]

    dlg_dict = dict(conn.execute("SELECT * FROM dialogs WHERE id = ?", (dlg_id,)).fetchone())
    rec_dict = dict(conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (rec_id,)).fetchone())
    assert _dialog_has_client_reply(conn, dlg_dict, rec_dict, dialogs_index=idx) is True
    assert _dialog_is_unread_awaiting_reply(conn, dlg_dict, rec_dict, dialogs_index=idx) is True

    replied_n = _sync_campaign_replies(conn, camp_id, acc_id, dialogs_index=idx)
    assert replied_n == 1
    row_rec = conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (rec_id,)).fetchone()
    assert row_rec["status"] == "replied"


def test_ro_conn_cache_eviction_and_schema_epoch(tmp_path: Path) -> None:
    if hasattr(app_db._RO_THREAD_LOCAL, "conns"):
        for _, old_c in list(app_db._RO_THREAD_LOCAL.conns.values()):
            try:
                old_c.close()
            except Exception:
                pass
        app_db._RO_THREAD_LOCAL.conns.clear()

    db_paths = [tmp_path / f"pool_evict_{i}.db" for i in range(6)]
    for p in db_paths:
        c = connect(p)
        init_db(c)
        c.close()

    opened = [get_thread_readonly_conn(p) for p in db_paths]
    assert len(opened) == 6
    conns_map = getattr(app_db._RO_THREAD_LOCAL, "conns", {})
    assert len(conns_map) <= app_db._RO_MAX_CONNS_PER_THREAD
    expected_tail = {str(p.resolve()) for p in db_paths[-app_db._RO_MAX_CONNS_PER_THREAD :]}
    assert set(conns_map.keys()) == expected_tail

    schema_db = tmp_path / "schema_epoch.db"
    wconn = connect(schema_db)
    try:
        init_db(wconn)
        ro = get_thread_readonly_conn(schema_db)
        cols_before = get_table_columns(ro, "leads")
        assert "test_perf_epoch_col" not in cols_before
        epoch_before = app_db._SCHEMA_EPOCH

        _ensure_column(wconn, "leads", "test_perf_epoch_col", "TEXT")
        wconn.commit()
        assert app_db._SCHEMA_EPOCH == epoch_before + 1

        cols_after = get_table_columns(ro, "leads")
        assert "test_perf_epoch_col" in cols_after
    finally:
        wconn.close()


def test_analytics_summary_invalidates_after_write(tmp_path: Path) -> None:
    conn = connect(tmp_path / "analytics_inv.db")
    init_db(conn)
    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        r1 = client.get("/api/analytics/summary", params={"period": "30d"})
        assert r1.status_code == 200
        assert r1.json()["funnel"]["total_leads"] == 0

        r_post = client.post(
            "/api/leads",
            json={"name": "Fresh Lead", "username": "fresh_lead_test", "status": "new"},
        )
        assert r_post.status_code in (200, 201)

        r2 = client.get("/api/analytics/summary", params={"period": "30d"})
        assert r2.status_code == 200
        assert r2.json()["funnel"]["total_leads"] == 1


def test_accounts_by_health_unknown_parity(tmp_path: Path) -> None:
    conn = connect(tmp_path / "health_unknown.db")
    try:
        init_db(conn)
        now = utc_now()
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            ("+79001110009", "data/sessions/demo_unk.session", "connected", 909, "acc_unk", "Acc Unk", now, now, "telegram"),
        )
        conn.commit()
        summary = get_analytics_summary(conn, period="30d")
        assert summary["accounts"]["by_health"]["unknown"] == 1
    finally:
        conn.close()


def test_analytics_unread_bumps_write_seq_and_inbox_sig_skips_uncommitted(tmp_path: Path) -> None:
    db_file = tmp_path / "unread_and_tx.db"
    conn = connect(db_file)
    init_db(conn)
    now = utc_now()
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 'telegram')
            """,
            ("+79001110010", "data/sessions/demo_unr.session", "connected", 910, "acc_unr", "Acc Unr", now, now),
        ).lastrowid
    )
    dlg_id = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_id, username, title, peer_type, unread_count,
                last_message_at, last_message_preview, last_from_peer, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'user', 0, ?, 'Hi', 0, ?, ?)
            """,
            (acc_id, 9910, "unr_peer", "Unread Peer", now, now, now),
        ).lastrowid
    )
    conn.commit()

    # Uncommitted write transaction must bypass _INBOX_ROWS_CACHE signature
    assert _inbox_cache_sig(conn) is not None
    conn.execute("UPDATE dialogs SET unread_count = 1 WHERE id = ?", (dlg_id,))
    assert getattr(conn, "in_transaction", False) is True
    assert _inbox_cache_sig(conn) is None
    conn.rollback()

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        seq_before = int(app.state._analytics_write_seq)
        r_sum1 = client.get("/api/analytics/summary", params={"period": "30d"})
        assert r_sum1.status_code == 200

        r_unr = client.post(f"/api/dialogs/{dlg_id}/unread")
        assert r_unr.status_code == 200
        assert int(app.state._analytics_write_seq) == seq_before + 1

        r_sum2 = client.get("/api/analytics/summary", params={"period": "30d"})
        assert r_sum2.status_code == 200


def test_auth_token_ram_cache_hit_and_logout_invalidation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    monkeypatch.setenv("MCP_API_KEY", "test-mcp-wave3")
    monkeypatch.setenv("CRM_ADMIN_PASSWORD", "Wave3StrongPass#1")
    monkeypatch.setenv("CRM_VLAD_PASSWORD", "Wave3VladPass#1")
    monkeypatch.setenv("CRM_OPERATOR_PASSWORD", "Wave3OpPass#1")
    app_crm_auth.invalidate_auth_token_cache()

    conn = connect(tmp_path / "auth_cache.db")
    init_db(conn)
    app = create_app(conn=conn, gateway=None)
    with TestClient(app, follow_redirects=False) as client:
        r_login = client.post(
            "/api/auth/login",
            json={"username": "tim", "password": "Wave3StrongPass#1"},
        )
        assert r_login.status_code == 200
        tok = r_login.json()["token"]

        # First authenticated call warms RAM cache from SQLite
        r_acc1 = client.get("/api/accounts")
        assert r_acc1.status_code == 200
        db_key = app_crm_auth._resolve_auth_db_key(conn)
        assert db_key is not None
        assert (db_key, tok) in app_crm_auth._TOKEN_USER_CACHE

        # Second authenticated call hits RAM cache cleanly
        r_acc2 = client.get("/api/accounts")
        assert r_acc2.status_code == 200

        # Logout must invalidate RAM cache & block subsequent calls immediately
        r_logout = client.post("/api/auth/logout")
        assert r_logout.status_code == 200
        assert (db_key, tok) not in app_crm_auth._TOKEN_USER_CACHE

        r_after = client.get("/api/accounts", headers={"Authorization": f"Bearer {tok}"})
        assert r_after.status_code == 401

        # Mixed Bearer + Cookie priority: uncached higher-priority Bearer (vlad) must NOT fall back to cached Cookie (tim)
        r_tim2 = client.post(
            "/api/auth/login",
            json={"username": "tim", "password": "Wave3StrongPass#1"},
        )
        assert r_tim2.status_code == 200
        tim_tok = r_tim2.json()["token"]
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {tim_tok}"}).status_code == 200

        with app_crm_auth.locked_conn(conn):
            conn.execute("SELECT 1").fetchone()
        r_vlad = client.post(
            "/api/auth/login",
            json={"username": "vlad", "password": "Wave3VladPass#1"},
        )
        assert r_vlad.status_code == 200
        vlad_tok = r_vlad.json()["token"]
        app_crm_auth.invalidate_auth_token_cache(token=vlad_tok)

        r_mixed = client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {vlad_tok}"},
            cookies={"foldesk_auth": tim_tok},
        )
        assert r_mixed.status_code == 200
        assert r_mixed.json()["user"]["username"] == "vlad"


def test_wave3_compact_leads_leadgen_daily_ro_and_inbox_limit(tmp_path: Path) -> None:
    db_file = tmp_path / "wave3_perf.db"
    conn = connect(db_file)
    init_db(conn)
    now = utc_now()
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 'telegram')
            """,
            ("+79001110021", "data/sessions/w3_acc.session", "connected", 921, "w3_acc", "W3 Acc", now, now),
        ).lastrowid
    )
    for i in range(4):
        lid = int(
            conn.execute(
                """
                INSERT INTO leads (
                    account_id, telegram_user_id, username, name, company, status,
                    note, offer_details, secondary_contact_json, description, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?)
                """,
                (
                    acc_id,
                    9500 + i,
                    f"w3_user_{i}",
                    f"W3 Lead {i}",
                    "W3Corp",
                    "X" * 300,
                    "Heavy offer details payload",
                    '[{"name":"Alt"}]',
                    "Long description for drawer only",
                    now,
                    now,
                ),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_id, username, title, peer_type, lead_id, unread_count,
                last_message_at, last_message_preview, last_from_peer, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'user', ?, 1, ?, 'Hi there', 1, ?, ?)
            """,
            (acc_id, 9500 + i, f"w3_user_{i}", f"W3 Lead {i}", lid, now, now, now),
        )
    conn.commit()

    # Verify get_leadgen_daily_analytics works cleanly on RO connection without write failure
    ro_conn = get_thread_readonly_conn(db_file)
    daily_ro = get_leadgen_daily_analytics(ro_conn, period="30d")
    assert daily_ro["total_leads_crm"] == 4

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        # 1. /api/leads?compact=1 strips heavy keys, truncates note, and invalidates cache on POST
        r_leads1 = client.get("/api/leads", params={"compact": 1})
        assert r_leads1.status_code == 200
        leads1 = r_leads1.json()
        assert len(leads1) == 4
        assert len(leads1[0]["note"]) == 240
        for heavy_k in ("offer_details", "secondary_contact_json", "description"):
            assert heavy_k not in leads1[0]
        assert len(app.state._leads_compact_cache) >= 1

        # 2. /api/analytics/leadgen-daily warms cache, then POST /api/leads invalidates both caches
        r_lg1 = client.get("/api/analytics/leadgen-daily", params={"period": "30d"})
        assert r_lg1.status_code == 200
        assert r_lg1.json()["total_leads_crm"] == 4

        r_create = client.post(
            "/api/leads",
            json={"name": "W3 Added", "username": "w3_added_user", "status": "talking"},
        )
        assert r_create.status_code in (200, 201)

        r_leads2 = client.get("/api/leads", params={"compact": 1})
        assert r_leads2.status_code == 200
        assert len(r_leads2.json()) == 5

        r_lg2 = client.get("/api/analytics/leadgen-daily", params={"period": "30d"})
        assert r_lg2.status_code == 200
        assert r_lg2.json()["total_leads_crm"] == 5

        # 3. /api/inbox?limit=2&with_counts=1&compact=1 caps returned rows while preserving total count
        # 3b. /api/inbox?limit=2 WITHOUT with_counts also caps returned rows
        r_inb_list = client.get("/api/inbox", params={"crm_only": 1, "limit": 2})
        assert r_inb_list.status_code == 200
        assert len(r_inb_list.json()) == 2

        r_inb = client.get(
            "/api/inbox", params={"crm_only": 1, "with_counts": 1, "compact": 1, "limit": 2}
        )
        assert r_inb.status_code == 200
        inb_data = r_inb.json()
        assert len(inb_data["dialogs"]) == 2
        assert inb_data["workspace_total_dialogs"] == 4
        assert "items" not in inb_data


def test_login_page_ux_and_safe_next_redirect(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    monkeypatch.setenv("MCP_API_KEY", "test-mcp-login-ux")
    monkeypatch.setenv("CRM_ADMIN_PASSWORD", "Wave3StrongPass#1")
    monkeypatch.setenv("CRM_VLAD_PASSWORD", "Wave3VladPass#1")
    monkeypatch.setenv("CRM_OPERATOR_PASSWORD", "Wave3OpPass#1")

    conn = connect(tmp_path / "login_ux.db")
    init_db(conn)
    app = create_app(conn=conn, gateway=None)
    with TestClient(app, follow_redirects=False) as client:
        r_login = client.get("/login")
        assert r_login.status_code == 200
        html = r_login.text
        assert "auth-login-hint" in html
        assert "login-password-toggle" in html
        assert "Wave3StrongPass#1" not in html
        assert "resolveSafeNextUrl" in html
        assert "new URL(raw, window.location.origin)" in html
        assert "![\\u0000-\\u001f\\u007f]" not in html  # escaped regex form checked below
        assert "[\\u0000-\\u001f\\u007f].test(raw)" in html or "[\\u0000-\\u001f\\u007f]/" in html

        r_non_root = client.get("/workspace-view?period=7d&stay=1")
        assert r_non_root.status_code == 302
        assert (
            r_non_root.headers["location"]
            == "/login?next=/workspace-view%3Fperiod%3D7d%26stay%3D1"
        )


def test_wave31_avatar_ro_fastpath_and_async_focus_today(
    tmp_path: Path, monkeypatch
) -> None:
    import app.main as app_main

    monkeypatch.setattr(app_inbox, "INBOX_MEDIA_DIR", tmp_path / "inbox_media")
    avatars_dir = app_inbox.INBOX_MEDIA_DIR / "avatars"
    avatars_dir.mkdir(parents=True, exist_ok=True)

    db_file = tmp_path / "wave31_perf.db"
    conn = connect(db_file)
    init_db(conn)
    now = utc_now()
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, 'connected', 931, 'w31_acc', 'W31 Acc', ?, ?, 'active', 'telegram')
            """,
            ("+79001110031", "data/sessions/w31_acc.session", now, now),
        ).lastrowid
    )
    lid = int(
        conn.execute(
            """
            INSERT INTO leads (
                account_id, telegram_user_id, username, name, company, status, created_at, updated_at
            ) VALUES (?, 9601, 'w31_user', 'W31 Lead', 'W31Corp', 'talking', ?, ?)
            """,
            (acc_id, now, now),
        ).lastrowid
    )
    did_jpg = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_id, username, title, peer_type, lead_id, unread_count,
                last_message_at, last_message_preview, last_from_peer, created_at, updated_at
            ) VALUES (?, 9601, 'w31_user', 'W31 Lead', 'user', ?, 1, ?, 'Ping', 1, ?, ?)
            """,
            (acc_id, lid, now, now, now),
        ).lastrowid
    )
    did_miss = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_id, username, title, peer_type, lead_id, unread_count,
                last_message_at, last_message_preview, last_from_peer, created_at, updated_at
            ) VALUES (?, 9602, 'w31_miss', 'Miss Lead', 'user', NULL, 0, ?, 'Hi', 0, ?, ?)
            """,
            (acc_id, now, now, now),
        ).lastrowid
    )
    conn.commit()

    jpg_bytes = b"\xff\xd8\xff\xe0" + b"W31JPG" * 24
    (avatars_dir / f"dialog_{did_jpg}.jpg").write_bytes(jpg_bytes)
    (avatars_dir / f"dialog_{did_miss}.none").write_text("1", encoding="utf-8")
    # Orphan jpg for nonexistent dialog must still 404
    (avatars_dir / "dialog_999999.jpg").write_bytes(jpg_bytes)

    async def _fail_fallback(*_args, **_kwargs):
        raise AssertionError("RO avatar fast-path should have handled cached disk hit without fallback")

    monkeypatch.setattr(app_main, "get_dialog_avatar_with_cache", _fail_fallback)

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        r_jpg = client.get(f"/api/dialogs/{did_jpg}/avatar")
        assert r_jpg.status_code == 200
        assert r_jpg.content == jpg_bytes
        assert r_jpg.headers.get("content-type", "").startswith("image/jpeg")
        assert "max-age=3600" in (r_jpg.headers.get("cache-control") or "")

        r_miss = client.get(f"/api/dialogs/{did_miss}/avatar")
        assert r_miss.status_code == 200
        assert r_miss.headers.get("content-type", "").startswith("image/svg+xml")
        assert "max-age=300" in (r_miss.headers.get("cache-control") or "")

        r_orphan = client.get("/api/dialogs/999999/avatar")
        assert r_orphan.status_code == 404

        r_focus = client.get("/api/focus/today")
        assert r_focus.status_code == 200
        focus_data = r_focus.json()
        assert isinstance(focus_data.get("waiting_reply"), list)
        assert len(focus_data["waiting_reply"]) == 1
        assert focus_data["waiting_reply"][0]["dialog_id"] == did_jpg
        assert isinstance(focus_data.get("counts"), dict)
        assert focus_data["counts"]["waiting_reply"] == 1


def test_wave32_leads_and_inbox_counts_cache_immune_to_presence_wal_churn(
    tmp_path: Path, monkeypatch
) -> None:
    import app.main as app_main

    db_file = tmp_path / "wave32_perf.db"
    conn = connect(db_file)
    init_db(conn)
    now = utc_now()
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, 'connected', 941, 'w32_acc', 'W32 Acc', ?, ?, 'active', 'telegram')
            """,
            ("+79001110041", "data/sessions/w32_acc.session", now, now),
        ).lastrowid
    )
    camp_id = int(
        conn.execute(
            """
            INSERT INTO campaigns (name, status, account_id, created_at, updated_at)
            VALUES ('W32 Camp', 'running', ?, ?, ?)
            """,
            (acc_id, now, now),
        ).lastrowid
    )
    conn.execute(
        """
        INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at)
        VALUES (?, 2, 12, 'Follow up', ?)
        """,
        (camp_id, now),
    )
    lid = int(
        conn.execute(
            """
            INSERT INTO leads (
                account_id, telegram_user_id, username, name, company, status, created_at, updated_at
            ) VALUES (?, 9701, 'w32_lead', 'W32 Lead', 'W32Corp', 'talking', ?, ?)
            """,
            (acc_id, now, now),
        ).lastrowid
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, status, current_step,
            last_sent_at, sent_account_id, created_at, updated_at
        ) VALUES (?, ?, 9701, 'w32_lead', 'in_progress', 1, '2026-12-01T10:00:00', ?, ?, ?)
        """,
        (camp_id, lid, acc_id, now, now),
    )
    did = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_id, username, title, peer_type, lead_id, unread_count,
                last_message_at, last_message_preview, last_from_peer, created_at, updated_at
            ) VALUES (?, 9701, 'w32_lead', 'W32 Lead', 'user', ?, 1, ?, 'Hello', 1, ?, ?)
            """,
            (acc_id, lid, now, now, now),
        ).lastrowid
    )
    conn.commit()

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        # 1. Warm /api/leads?compact=1 & /api/inbox/counts + verify next_followup_at from _build_enrich_cache
        r_leads1 = client.get("/api/leads", params={"compact": 1})
        assert r_leads1.status_code == 200
        leads1 = r_leads1.json()
        assert len(leads1) == 1
        assert leads1[0]["next_followup_at"] == "2026-12-01T22:00:00"
        assert leads1[0]["sent_account_username"] == "w32_acc"

        r_cnt1 = client.get(
            "/api/inbox/counts", params={"account_id": 0, "crm_only": 1}
        )
        assert r_cnt1.status_code == 200
        assert r_cnt1.json()["workspace_total_dialogs"] == 1

        # 2. Simulate presence WAL write (unrelated to leads/dialogs/recipients/messages) -> cache MUST still hit
        r_pres = client.post(
            f"/api/dialogs/{did}/presence",
            json={"actor": "tim", "action": "viewing"},
        )
        assert r_pres.status_code == 200

        search_calls = {"n": 0}
        count_calls = {"n": 0}
        orig_search = app_main.search_leads
        orig_counts = app_main.get_inbox_counts

        def _counting_search(*a, **kw):
            search_calls["n"] += 1
            return orig_search(*a, **kw)

        def _counting_counts(*a, **kw):
            count_calls["n"] += 1
            return orig_counts(*a, **kw)

        monkeypatch.setattr(app_main, "search_leads", _counting_search)
        monkeypatch.setattr(app_main, "get_inbox_counts", _counting_counts)

        # Immediately (0s wait): watermark matches despite presence WAL churn -> 0 full rebuilds
        r_leads2 = client.get("/api/leads", params={"compact": 1})
        assert r_leads2.status_code == 200 and len(r_leads2.json()) == 1
        r_cnt2 = client.get(
            "/api/inbox/counts", params={"account_id": 0, "crm_only": 1}
        )
        assert r_cnt2.status_code == 200 and r_cnt2.json()["workspace_total_dialogs"] == 1
        assert search_calls["n"] == 0
        assert count_calls["n"] == 0

        # Direct external SQLite write bypassing HTTP _db_write_seq -> immediately detected (0ms staleness!)
        ext_conn = connect(db_file)
        try:
            lid2 = int(
                ext_conn.execute(
                    """
                    INSERT INTO leads (
                        account_id, telegram_user_id, username, name, company, status, created_at, updated_at
                    ) VALUES (?, 9702, 'w32_ext', 'W32 Ext', 'ExtCorp', 'new', ?, ?)
                    """,
                    (acc_id, now, now),
                ).lastrowid
            )
            ext_conn.execute(
                """
                INSERT INTO dialogs (
                    account_id, peer_id, username, title, peer_type, lead_id, unread_count,
                    last_message_at, last_message_preview, last_from_peer, created_at, updated_at
                ) VALUES (?, 9702, 'w32_ext', 'W32 Ext', 'user', ?, 1, ?, 'Ext', 1, ?, ?)
                """,
                (acc_id, lid2, now, now, now),
            )
            ext_conn.commit()
        finally:
            ext_conn.close()

        r_leads3 = client.get("/api/leads", params={"compact": 1})
        assert r_leads3.status_code == 200
        assert len(r_leads3.json()) == 2
        assert search_calls["n"] == 1

        r_cnt3 = client.get("/api/inbox/counts", params={"account_id": 0, "crm_only": 1})
        assert r_cnt3.status_code == 200
        assert r_cnt3.json()["workspace_total_dialogs"] == 2
        assert count_calls["n"] == 1

        # 3. Async RO GET /api/pipeline/stages and GET /api/accounts return 200
        r_stages = client.get("/api/pipeline/stages")
        assert r_stages.status_code == 200
        assert isinstance(r_stages.json(), list) and len(r_stages.json()) >= 5

        r_accs = client.get("/api/accounts")
        assert r_accs.status_code == 200
        accs = r_accs.json()
        assert len(accs) == 1 and accs[0]["telegram_username"] == "w32_acc"

        # 4. Duplicate account in DB -> RO deduplicate_accounts raises readonly, _call_ro_async falls back to RW cleanly
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, 'error', 941, 'w32_acc', 'W32 Dup', ?, ?, 'active', 'telegram')
            """,
            ("+79001110041", "data/sessions/w32_dup.session", now, now),
        )
        conn.commit()
        r_accs_dup = client.get("/api/accounts")
        assert r_accs_dup.status_code == 200
        assert len(r_accs_dup.json()) == 1

        # 5. Uncommitted write (conn.in_transaction == True) -> _call_ro_async routes via conn itself
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
                created_at, updated_at, health, provider
            ) VALUES (?, ?, 'connected', 949, 'w32_uncommitted', 'Uncommitted Acc', ?, ?, 'active', 'telegram')
            """,
            ("+79001110049", "data/sessions/w32_uncom.session", now, now),
        )
        assert getattr(conn, "in_transaction", False) is True
        r_accs_uncom = client.get("/api/accounts")
        assert r_accs_uncom.status_code == 200
        assert len(r_accs_uncom.json()) == 2
        conn.rollback()


def test_wave32_build_enrich_cache_works_without_campaign_recipients_read_at_col(
    tmp_path: Path,
) -> None:
    from app.leads import search_leads

    conn = connect(tmp_path / "no_read_at.db")
    init_db(conn)
    now = utc_now()
    # Fresh init_db has no campaign_recipients.read_at until ensure_funnel_columns runs
    cols = {r[1] for r in conn.execute("PRAGMA table_info(campaign_recipients)").fetchall()}
    assert "read_at" not in cols
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (phone, session_path, status, created_at, updated_at, provider)
            VALUES ('+79001119999', 'data/sessions/no_ra.session', 'connected', ?, ?, 'telegram')
            """,
            (now, now),
        ).lastrowid
    )
    camp_id = int(
        conn.execute(
            "INSERT INTO campaigns (name, status, account_id, created_at, updated_at) VALUES ('NR', 'running', ?, ?, ?)",
            (acc_id, now, now),
        ).lastrowid
    )
    lid = int(
        conn.execute(
            "INSERT INTO leads (account_id, username, name, status, created_at, updated_at) VALUES (?, 'nr_user', 'NR User', 'new', ?, ?)",
            (acc_id, now, now),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO campaign_recipients (campaign_id, lead_id, username, status, current_step, created_at, updated_at) VALUES (?, ?, 'nr_user', 'pending', 0, ?, ?)",
        (camp_id, lid, now, now),
    )
    conn.commit()
    rows = search_leads(conn, "", None, None)
    assert len(rows) == 1 and rows[0]["username"] == "nr_user"


def test_wave33_async_index_request_state_user_and_chunked_backup(tmp_path, monkeypatch):
    import asyncio
    import inspect
    import threading
    from unittest.mock import MagicMock

    import app.crm_auth as crm_auth
    import app.outreach as outreach_mod
    from app.cloud_persistence import backup_to_cloud
    from app.db import init_db
    from app.main import create_app

    assert crm_auth._TOKEN_USER_CACHE_TTL >= 60.0

    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    monkeypatch.setenv("MCP_API_KEY", "test-mcp-w33")
    monkeypatch.setenv("CRM_ADMIN_PASSWORD", "SecretPass123!")
    monkeypatch.setenv("CRM_VLAD_PASSWORD", "VladPass123!")
    monkeypatch.setenv("CRM_OPERATOR_PASSWORD", "OpPass123!")
    crm_auth.invalidate_auth_token_cache()

    db_file = tmp_path / "w33.db"
    conn = connect(db_file)
    init_db(conn)
    now = "2026-06-01T10:00:00"
    conn.execute(
        """
        INSERT INTO accounts (phone, session_path, proxy_url, status, created_at, updated_at, provider)
        VALUES ('+79001230001', 'data/sessions/w33.session', 'http://secret:pass@1.2.3.4:8080', 'connected', ?, ?, 'telegram')
        """,
        (now, now),
    )
    conn.commit()

    app = create_app(conn=conn)
    index_routes = [r for r in app.routes if getattr(r, "path", None) == "/"]
    assert index_routes and inspect.iscoroutinefunction(index_routes[0].endpoint)

    from fastapi.testclient import TestClient

    with TestClient(app, follow_redirects=False) as client:
        resp_login = client.post(
            "/api/auth/login", json={"username": "tim", "password": "SecretPass123!"}
        )
        assert resp_login.status_code == 200
        assert client.get("/").status_code == 200

        # Prime auth cache, then assert /api/accounts uses request.state.crm_user without DB lookup
        assert client.get("/api/accounts").status_code == 200
        monkeypatch.setattr(
            crm_auth,
            "resolve_request_crm_user",
            MagicMock(side_effect=AssertionError("unexpected DB auth resolution")),
        )
        resp_accs = client.get("/api/accounts")
        assert resp_accs.status_code == 200
        accs = resp_accs.json()
        assert accs and "secret:pass@" in str(accs[0].get("proxy_url") or "")

    # Verify chunked backup_to_cloud invocation and clean DB copy
    import types

    uploaded_payloads: list[dict] = []

    class _FakeHttpxClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def put(self, url, **kwargs):
            uploaded_payloads.append({"url": url, **kwargs})
            return types.SimpleNamespace(status_code=200, text="ok")

    import app.cloud_persistence as cp_mod

    monkeypatch.setattr(
        cp_mod,
        "_resolve_r2_config",
        lambda _c=None: {
            "account_id": "acc",
            "access_key": "ak",
            "secret_key": "sk",
            "bucket": "test-bucket",
        },
    )
    monkeypatch.setattr(cp_mod.httpx, "Client", _FakeHttpxClient)
    backup_calls: list[dict] = []

    class _SrcProxy:
        def __init__(self, inner):
            self._inner = inner

        def backup(self, target, **kwargs):
            backup_calls.append(dict(kwargs))
            return self._inner.backup(target, **kwargs)

        def __getattr__(self, item):
            return getattr(self._inner, item)

    monkeypatch.setattr(
        cp_mod,
        "locked_raw_connection",
        lambda c: __import__("contextlib").nullcontext(_SrcProxy(c)),
    )
    b_res = backup_to_cloud(conn=conn, db_path=db_file)
    assert b_res.get("ok") is True
    assert uploaded_payloads
    assert backup_calls and backup_calls[0].get("pages") == 100
    assert backup_calls[0].get("sleep") == 0.01

    # Verify run_autopilot_tick executes preflight/status off the event-loop thread
    preflight_threads: list[int] = []
    orig_heal = outreach_mod.heal_transient_failed_recipients

    def _spy_heal(c, *a, **kw):
        preflight_threads.append(threading.get_ident())
        return orig_heal(c, *a, **kw)

    monkeypatch.setattr(outreach_mod, "heal_transient_failed_recipients", _spy_heal)
    main_tid = threading.get_ident()
    tick_res = asyncio.run(outreach_mod.run_autopilot_tick(conn, force=True))
    assert tick_res.get("ok") is True
    assert preflight_threads and all(tid != main_tid for tid in preflight_threads)
    conn.close()


def test_wave34_lockfree_uncommitted_tx_and_noise_free_watermark(tmp_path):
    import threading
    import time
    from fastapi.testclient import TestClient

    from app.db import init_db, locked_conn
    from app.main import _conn_has_uncommitted_tx, _leads_logical_watermark, create_app

    db_file = tmp_path / "w34.db"
    conn = connect(db_file)
    init_db(conn)
    now = "2026-06-01T10:00:00"
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (phone, session_path, status, created_at, updated_at, provider)
            VALUES ('+79001230099', 'data/sessions/w34.session', 'connected', ?, ?, 'telegram')
            """,
            (now, now),
        ).lastrowid
    )
    lead_id = int(
        conn.execute(
            "INSERT INTO leads (account_id, username, name, status, created_at, updated_at) VALUES (?, 'w34_user', 'W34 Lead', 'new', ?, ?)",
            (acc_id, now, now),
        ).lastrowid
    )
    dlg_id = int(
        conn.execute(
            """
            INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, unread_count, last_message_at, last_from_peer, archived, lead_id, created_at, updated_at)
            VALUES (?, 'user', 998877, 'w34_user', 'W34 Lead', 1, '2026-06-01T09:50:00', 1, 0, ?, ?, ?)
            """,
            (acc_id, lead_id, now, now),
        ).lastrowid
    )
    conn.execute("UPDATE leads SET dialog_id = ? WHERE id = ?", (dlg_id, lead_id))
    conn.commit()

    # 1. _conn_has_uncommitted_tx reflects raw uncommitted SQL & transaction() and clears on commit
    assert _conn_has_uncommitted_tx(conn) is False
    conn.execute("UPDATE leads SET name = 'Temp' WHERE id = ?", (lead_id,))
    assert _conn_has_uncommitted_tx(conn) is True
    conn.commit()
    assert _conn_has_uncommitted_tx(conn) is False
    with conn.transaction():
        assert _conn_has_uncommitted_tx(conn) is True
    assert _conn_has_uncommitted_tx(conn) is False

    # 2. Updating ONLY dialogs.updated_at must not mutate _leads_logical_watermark;
    # mutating semantic columns must invalidate immediately.
    wm0 = _leads_logical_watermark(conn)
    conn.execute("UPDATE dialogs SET updated_at = '2026-06-01T12:00:00' WHERE id = ?", (dlg_id,))
    conn.commit()
    assert _leads_logical_watermark(conn) == wm0

    conn.execute("UPDATE dialogs SET unread_count = 0 WHERE id = ?", (dlg_id,))
    conn.commit()
    wm1 = _leads_logical_watermark(conn)
    assert wm1 != wm0

    conn.execute("UPDATE dialogs SET last_message_at = '2026-06-01T12:05:00' WHERE id = ?", (dlg_id,))
    conn.commit()
    wm2 = _leads_logical_watermark(conn)
    assert wm2 != wm1

    conn.execute("UPDATE dialogs SET archived = 1 WHERE id = ?", (dlg_id,))
    conn.commit()
    wm3 = _leads_logical_watermark(conn)
    assert wm3 != wm2

    conn.execute("UPDATE leads SET updated_at = '2026-06-01T12:10:00' WHERE id = ?", (lead_id,))
    conn.commit()
    assert _leads_logical_watermark(conn) != wm3

    # 3. _conn_has_uncommitted_tx and /api/leads?compact=1 + /api/inbox/counts
    # do NOT block on conn._lock while a worker thread holds locked_conn(conn).
    app = create_app(conn=conn)
    hold_started = threading.Event()
    release_hold = threading.Event()

    def _hold_conn_lock():
        with locked_conn(conn):
            hold_started.set()
            release_hold.wait(timeout=3.0)

    holder = threading.Thread(target=_hold_conn_lock, daemon=True)
    holder.start()
    assert hold_started.wait(timeout=1.0)
    try:
        t0 = time.perf_counter()
        assert _conn_has_uncommitted_tx(conn) is False
        assert (time.perf_counter() - t0) < 0.25

        with TestClient(app) as client:
            t1 = time.perf_counter()
            r_leads = client.get("/api/leads?compact=1")
            r_cnt = client.get("/api/inbox/counts?account_id=0&crm_only=1")
            elapsed = time.perf_counter() - t1
            assert r_leads.status_code == 200
            assert r_cnt.status_code == 200
            assert elapsed < 1.5
    finally:
        release_hold.set()
        holder.join(timeout=2.0)

    # 4. read_outbox_max_id changes must invalidate /api/leads?compact=1 immediately (0ms staleness)
    from app.funnel_analytics import apply_read_outbox_update, ensure_funnel_columns

    ensure_funnel_columns(conn)
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 105, 'out', 'Ping', '2026-06-01T12:15:00', ?, ?)
        """,
        (dlg_id, now, now),
    )
    conn.execute(
        "UPDATE dialogs SET unread_count = 0, last_from_peer = 0, read_outbox_max_id = 100 WHERE id = ?",
        (dlg_id,),
    )
    conn.commit()
    with TestClient(app) as client2:
        r_before = client2.get("/api/leads?compact=1")
        assert r_before.status_code == 200
        lead_before = next(x for x in r_before.json() if x["id"] == lead_id)
        assert lead_before["read_status"] == "unread"
        assert lead_before["last_message_is_read"] is False

        apply_read_outbox_update(conn, acc_id, 998877, 105)
        r_after = client2.get("/api/leads?compact=1")
        assert r_after.status_code == 200
        lead_after = next(x for x in r_after.json() if x["id"] == lead_id)
        assert lead_after["read_status"] == "read"
        assert lead_after["last_message_is_read"] is True
        assert lead_after["read_outbox_max_id"] == 105
    conn.close()


def test_wave34_single_flight_coalescing_shield_and_error_cleanup(tmp_path, monkeypatch):
    import asyncio
    import httpx
    import app.main as main_mod
    from app.db import init_db

    db_file = tmp_path / "w34_sf.db"
    conn = connect(db_file)
    init_db(conn)
    app = main_mod.create_app(conn=conn)

    leads_calls = 0
    cnt_calls = 0
    fail_next = False

    def _fake_leads(ro_c, *a, **kw):
        nonlocal leads_calls, fail_next
        leads_calls += 1
        time.sleep(0.06)
        if fail_next:
            raise ValueError("boom_leads")
        return (1, 2), b'[{"id":1}]'

    def _fake_cnt(ro_c, *a, **kw):
        nonlocal cnt_calls
        cnt_calls += 1
        time.sleep(0.06)
        return (1, 2), b'{"all":0}'

    monkeypatch.setattr(
        main_mod, "_search_leads_enriched_json_bytes_with_watermark", _fake_leads
    )
    monkeypatch.setattr(
        main_mod, "_fetch_inbox_counts_bundle_json_bytes_with_watermark", _fake_cnt
    )

    async def _run_scenario():
        nonlocal fail_next
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as ac:
            # Coalesce concurrent cache misses & shield second caller from first cancellation
            t1 = asyncio.create_task(ac.get("/api/leads?compact=1"))
            t2 = asyncio.create_task(ac.get("/api/leads?compact=1"))
            await asyncio.sleep(0.01)
            t1.cancel()
            res2 = await t2
            try:
                await t1
            except asyncio.CancelledError:
                pass
            assert res2.status_code == 200
            assert leads_calls == 1

            c1, c2 = await asyncio.gather(
                ac.get("/api/inbox/counts?account_id=0&crm_only=1"),
                ac.get("/api/inbox/counts?account_id=0&crm_only=1"),
            )
            assert c1.status_code == 200 and c2.status_code == 200
            assert cnt_calls == 1

            # Error propagation & cleanup allows clean retry
            app.state._leads_compact_cache.clear()
            fail_next = True
            err1, err2 = await asyncio.gather(
                ac.get("/api/leads?compact=1"),
                ac.get("/api/leads?compact=1"),
            )
            assert err1.status_code == 400 and err2.status_code == 400
            assert not app.state._leads_inflight

            fail_next = False
            ok_retry = await ac.get("/api/leads?compact=1")
            assert ok_retry.status_code == 200

    asyncio.run(_run_scenario())
    conn.close()


def test_wave4_windowed_leads_exact_aggregates_parity_and_watermark(tmp_path):
    from fastapi.testclient import TestClient

    from app.db import init_db
    from app.funnel_analytics import apply_read_outbox_update, ensure_funnel_columns
    from app.main import create_app

    db_file = tmp_path / "w4.db"
    conn = connect(db_file)
    init_db(conn)
    ensure_funnel_columns(conn)
    now = "2026-06-10T10:00:00"
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (phone, session_path, status, created_at, updated_at, provider)
            VALUES ('+79001230444', 'data/sessions/w4.session', 'connected', ?, ?, 'telegram')
            """,
            (now, now),
        ).lastrowid
    )

    seeded = [
        ("new", 1000, "none", None, "New A", "2026-06-10T10:01:00"),
        ("new", 2000, "waiting_videos", None, "New B", "2026-06-10T10:02:00"),
        ("new", 3000, "videos_silent_24h", None, "New C", "2026-06-10T10:03:00"),
        ("new", 0, "none", None, "New ZeroAmt", "2026-06-10T10:04:00"),
        ("talking", 500, "waiting_videos", "Call scheduled", "Talk Call", "2026-06-10T10:05:00"),
        ("call_scheduled", 1200, "none", None, "Call Stage", "2026-06-10T10:06:00"),
        ("won", 4500, "none", None, "Won A", "2026-06-10T10:07:00"),
        ("lost", 900, "none", None, "Lost A", "2026-06-10T10:08:00"),
    ]
    lead_ids: list[int] = []
    for idx, (st, amt, vs, at_st, name, ts) in enumerate(seeded, start=1):
        lid = int(
            conn.execute(
                """
                INSERT INTO leads (
                    account_id, telegram_user_id, username, name, status,
                    amount, video_status, airtable_status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (acc_id, 5000 + idx, f"w4_u{idx}", name, st, amt, vs, at_st, ts, ts),
            ).lastrowid
        )
        lead_ids.append(lid)

    dlg_id = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title, unread_count,
                last_message_at, last_from_peer, archived, read_outbox_max_id, lead_id, created_at, updated_at
            )
            VALUES (?, 'user', 5004, 'w4_u4', 'New NullAmt', 0, '2026-06-10T10:04:00', 0, 0, 10, ?, ?, ?)
            """,
            (acc_id, lead_ids[3], now, now),
        ).lastrowid
    )
    conn.execute("UPDATE leads SET dialog_id = ? WHERE id = ?", (dlg_id, lead_ids[3]))
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 15, 'out', 'Hello', '2026-06-10T10:04:00', ?, ?)
        """,
        (dlg_id, now, now),
    )
    conn.commit()

    app = create_app(conn=conn)
    with TestClient(app) as client:
        full_resp = client.get("/api/leads?compact=1")
        assert full_resp.status_code == 200
        full_list = full_resp.json()
        assert isinstance(full_list, list) and len(full_list) == len(seeded)
        full_by_id = {item["id"]: item for item in full_list}

        win_resp = client.get("/api/leads?compact=1&per_stage=2")
        assert win_resp.status_code == 200
        win_data = win_resp.json()
        assert isinstance(win_data, dict)
        assert win_data["total"] == 8
        assert win_data["truncated"] is True
        assert win_data["per_stage"] == 2
        assert win_data["stage_counts"] == {
            "new": 4,
            "talking": 1,
            "call_scheduled": 1,
            "won": 1,
            "lost": 1,
        }
        assert win_data["stage_sums"] == {
            "new": 6000,
            "talking": 500,
            "call_scheduled": 1200,
            "won": 4500,
            "lost": 900,
        }
        assert win_data["totals"] == {
            "total_leads": 8,
            "pipeline_value": 7700,
            "won_value": 4500,
            "lost_value": 900,
            "unqualified_value": 0,
            "total_pool_money": 12200,
            "active_leads_count": 6,
            "won_leads_count": 1,
            "unqualified_leads_count": 0,
        }
        assert win_data["chip_counts"] == {
            "all": 8,
            "waiting_videos": 2,
            "videos_silent_24h": 1,
            "calls": 2,
            "whales": 0,
        }

        items = win_data["items"]
        new_items = [x for x in items if x["status"] == "new"]
        assert len(new_items) == 2
        assert {x["id"] for x in new_items} == {lead_ids[2], lead_ids[3]}
        assert len(items) == 6
        for item in items:
            assert item == full_by_id[item["id"]]

        # Noise in dialogs.updated_at alone must NOT break cache or alter output;
        # mutating read_outbox_max_id must invalidate immediately (0ms staleness).
        u4_before = next(x for x in items if x["id"] == lead_ids[3])
        assert u4_before["read_status"] == "unread"
        assert u4_before["last_message_is_read"] is False

        conn.execute(
            "UPDATE dialogs SET updated_at = '2026-06-10T12:00:00' WHERE id = ?",
            (dlg_id,),
        )
        conn.commit()
        cached_resp = client.get("/api/leads?compact=1&per_stage=2")
        assert cached_resp.status_code == 200
        assert cached_resp.json()["totals"] == win_data["totals"]

        apply_read_outbox_update(conn, acc_id, 5004, 15)
        after_read_resp = client.get("/api/leads?compact=1&per_stage=2")
        assert after_read_resp.status_code == 200
        u4_after = next(
            x for x in after_read_resp.json()["items"] if x["id"] == lead_ids[3]
        )
        assert u4_after["read_status"] == "read"
        assert u4_after["last_message_is_read"] is True
        assert u4_after["read_outbox_max_id"] == 15

        # Mutating lead amount/status updates windowed totals immediately
        conn.execute(
            "UPDATE leads SET amount = 2500, status = 'won', updated_at = '2026-06-10T12:05:00' WHERE id = ?",
            (lead_ids[0],),
        )
        conn.commit()
        after_mut = client.get("/api/leads?compact=1&per_stage=2").json()
        assert after_mut["stage_counts"]["new"] == 3
        assert after_mut["stage_counts"]["won"] == 2
        assert after_mut["totals"]["won_value"] == 7000
        assert after_mut["totals"]["pipeline_value"] == 6700

        # Non-empty q with per_stage returns complete search match envelope (truncated=False)
        q_resp = client.get("/api/leads?compact=1&per_stage=2&q=Talk")
        assert q_resp.status_code == 200
        q_data = q_resp.json()
        assert q_data["truncated"] is False
        assert q_data["total"] == 1
        assert [x["id"] for x in q_data["items"]] == [lead_ids[4]]

    conn.close()







