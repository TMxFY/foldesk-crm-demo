from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

import app.db as app_db
from app.analytics import get_analytics_summary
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
