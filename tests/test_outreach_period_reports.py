"""Tests for strictly period-only ('1d'/'7d') outreach reports and unanswered dialogs by account."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.ai_inbox import ensure_ai_inbox_columns
from app.analytics import (
    compute_outreach_period_report,
    get_analytics_summary,
    normalize_outreach_report_period,
)
from app.db import connect, init_db
from app.digest import (
    build_outreach_period_report,
    format_outreach_period_report,
    send_outreach_period_report,
)
from app.funnel_analytics import ensure_funnel_columns
from app.leads import create_lead
from app.main import create_app
from app.mcp_server import handle_jsonrpc_message


class _MockTelegramResp:
    def __init__(self, body: dict, status: int = 200):
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.status = status
        self.code = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _seed_period_report_fixture(conn: sqlite3.Connection) -> dict:
    """Seed deterministic fixture with 4 accounts (active, frozen, unauthorized, banned) and 3 time buckets."""
    fixed_now = datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc)
    today_dt = fixed_now
    day_3_dt = fixed_now - timedelta(days=3)
    day_12_dt = fixed_now - timedelta(days=12)
    day_15_dt = fixed_now - timedelta(days=15)

    def iso(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%dT%H:%M:%S")

    today_iso = iso(today_dt)
    d3_iso = iso(day_3_dt)
    d12_iso = iso(day_12_dt)
    d15_iso = iso(day_15_dt)

    # Accounts: active, frozen (connected + health='frozen'), unauthorized, banned (0 unanswered)
    acc_active = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, telegram_user_id, telegram_username, telegram_name,
                session_path, status, health, daily_limit, sent_today, sent_date,
                created_at, updated_at
            ) VALUES ('+79001110001', 1001, 'active_sender', 'Active Sender', 'a1.session', 'connected', 'active', 20, 4, ?, ?, ?)
            """,
            (today_iso[:10], d15_iso, today_iso),
        ).lastrowid
    )
    acc_frozen = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, telegram_user_id, telegram_username, telegram_name,
                session_path, status, health, last_error, daily_limit, sent_today, sent_date,
                created_at, updated_at
            ) VALUES ('+79001110002', 1002, 'frozen_sender', 'Frozen Sender', 'a2.session', 'connected', 'frozen', 'Account frozen by Telegram (@SpamBot)', 20, 0, NULL, ?, ?)
            """,
            (d15_iso, today_iso),
        ).lastrowid
    )
    acc_unauth = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, telegram_user_id, telegram_username, telegram_name,
                session_path, status, health, last_error, daily_limit, sent_today, sent_date,
                created_at, updated_at
            ) VALUES ('+79001110003', 1003, 'dropped_sender', 'Dropped Sender', 'a3.session', 'error', 'unauthorized', 'AuthKeyDuplicatedError', 20, 0, NULL, ?, ?)
            """,
            (d15_iso, today_iso),
        ).lastrowid
    )
    acc_banned = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, telegram_user_id, telegram_username, telegram_name,
                session_path, status, health, last_error, daily_limit, sent_today, sent_date,
                created_at, updated_at
            ) VALUES ('+79001110004', 1004, 'banned_zero', 'Banned Zero', 'a4.session', 'error', 'banned', 'UserDeactivatedBanError', 20, 0, NULL, ?, ?)
            """,
            (d15_iso, today_iso),
        ).lastrowid
    )

    camp_id = int(
        conn.execute(
            """
            INSERT INTO campaigns (name, account_id, account_ids_json, daily_limit, status, created_at, updated_at)
            VALUES ('SoftUGC — Period Test', ?, ?, 20, 'running', ?, ?)
            """,
            (acc_active, json.dumps([acc_active, acc_frozen, acc_unauth]), d15_iso, today_iso),
        ).lastrowid
    )

    def add_contact(
        *,
        peer_id: int,
        username: str,
        name: str,
        acc_id: int,
        sent_at: str,
        rec_status: str,
        lead_status: str = "talking",
        last_from_peer: int = 0,
        last_msg_at: str | None = None,
        reply_text: str | None = None,
        reply_at: str | None = None,
        ai_intent: str | None = None,
        extra_intent: str | None = None,
        rec_updated_at: str | None = None,
    ) -> tuple[int, int]:
        lead = create_lead(
            conn,
            name=name,
            username=username,
            telegram_user_id=peer_id,
            status=lead_status,
            account_id=acc_id,
        )
        extra = json.dumps({"reply_intent": extra_intent}) if extra_intent else None
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id, sent_account_id,
                telegram_user_id, username, name, step1_text, current_step, status,
                last_sent_at, extra_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Hey SoftUGC!', 1, ?, ?, ?, ?, ?)
            """,
            (
                camp_id,
                lead["id"],
                acc_id,
                acc_id,
                peer_id,
                username,
                name,
                rec_status,
                sent_at,
                extra,
                sent_at,
                rec_updated_at or reply_at or sent_at,
            ),
        )
        eff_last_at = last_msg_at or reply_at or sent_at
        dlg_id = int(
            conn.execute(
                """
                INSERT INTO dialogs (
                    account_id, peer_type, peer_id, username, title, is_group,
                    unread_count, last_message_at, last_message_preview, last_from_peer,
                    lead_id, ai_intent, created_at, updated_at
                ) VALUES (?, 'user', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acc_id,
                    peer_id,
                    username,
                    name,
                    1 if last_from_peer else 0,
                    eff_last_at,
                    (reply_text or "Hey SoftUGC!")[:120],
                    last_from_peer,
                    lead["id"],
                    ai_intent,
                    sent_at,
                    eff_last_at,
                ),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) "
            "VALUES (?, ?, 'out', 'Hey SoftUGC!', ?, ?, ?)",
            (dlg_id, peer_id * 10 + 1, sent_at, sent_at, sent_at),
        )
        if reply_text and reply_at:
            conn.execute(
                "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) "
                "VALUES (?, ?, 'in', ?, ?, ?, ?)",
                (dlg_id, peer_id * 10 + 2, reply_text, reply_at, reply_at, reply_at),
            )
            if not last_from_peer:
                out_after = eff_last_at
                conn.execute(
                    "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) "
                    "VALUES (?, ?, 'out', 'Thanks for reply!', ?, ?, ?)",
                    (dlg_id, peer_id * 10 + 3, out_after, out_after, out_after),
                )
        return int(lead["id"]), dlg_id

    # --- 15 days ago (OUTSIDE both 1d and 7d) ---
    # Old replied positive whose recipient.updated_at was bumped TODAY (must NOT leak into 1d/7d!)
    add_contact(
        peer_id=2001, username="old_pos_bumped", name="Old Pos", acc_id=acc_active,
        sent_at=d15_iso, rec_status="replied", last_from_peer=0,
        last_msg_at=iso(day_15_dt + timedelta(hours=2)),
        reply_text="Yes let's talk!", reply_at=iso(day_15_dt + timedelta(hours=1)),
        ai_intent="hot_positive", rec_updated_at=today_iso,
    )
    add_contact(
        peer_id=2002, username="old_neg", name="Old Neg", acc_id=acc_active,
        sent_at=d15_iso, rec_status="replied", last_from_peer=0,
        last_msg_at=iso(day_15_dt + timedelta(hours=2)),
        reply_text="Not interested, thanks", reply_at=iso(day_15_dt + timedelta(hours=1)),
        ai_intent="not_interested",
    )
    add_contact(
        peer_id=2003, username="old_q", name="Old Q", acc_id=acc_active,
        sent_at=d15_iso, rec_status="replied", last_from_peer=0,
        last_msg_at=iso(day_15_dt + timedelta(hours=2)),
        reply_text="How much does it cost?", reply_at=iso(day_15_dt + timedelta(hours=1)),
        ai_intent="pricing_question",
    )
    # Old sent 15d ago, replied TODAY (must count in 1d & 7d replies, NOT in 1d/7d sent!)
    add_contact(
        peer_id=2004, username="old_sent_replied_today", name="Late Reply", acc_id=acc_active,
        sent_at=d15_iso, rec_status="replied", last_from_peer=1,
        reply_text="Sure, send me examples and demo please!", reply_at=today_iso,
        ai_intent="demo_request",
    )
    # Old unanswered dialog on FROZEN account from 12 days ago (must appear in unanswered!)
    add_contact(
        peer_id=2005, username="frozen_hang_old", name="Frozen Old", acc_id=acc_frozen,
        sent_at=d12_iso, rec_status="replied", last_from_peer=1,
        reply_text="What is your pricing?", reply_at=d12_iso,
        ai_intent="pricing_question",
    )

    # --- 3 days ago (INSIDE 7d, OUTSIDE 1d) ---
    add_contact(
        peer_id=3001, username="week_sent_only", name="Week Sent", acc_id=acc_active,
        sent_at=d3_iso, rec_status="in_progress", last_from_peer=0,
    )
    # Replied 3d ago on FROZEN account (still unanswered!)
    add_contact(
        peer_id=3002, username="frozen_hang_week", name="Frozen Week", acc_id=acc_frozen,
        sent_at=d3_iso, rec_status="replied", last_from_peer=1,
        reply_text="Interested! Let's jump on a call", reply_at=d3_iso,
        ai_intent="hot_positive",
    )
    # Replied 3d ago on UNAUTHORIZED dropped account (still unanswered!)
    add_contact(
        peer_id=3003, username="dropped_hang_week", name="Dropped Week", acc_id=acc_unauth,
        sent_at=d3_iso, rec_status="replied", last_from_peer=1,
        reply_text="Не интересно, спасибо", reply_at=d3_iso,
        ai_intent="not_interested",
    )

    # --- TODAY (INSIDE both 1d and 7d) ---
    # 1. Sent today, no reply yet
    add_contact(
        peer_id=4001, username="today_sent_only", name="Today Sent", acc_id=acc_active,
        sent_at=today_iso, rec_status="in_progress", last_from_peer=0,
    )
    # 2. Sent today, replied positive (we already answered -> NOT unanswered)
    add_contact(
        peer_id=4002, username="today_pos_answered", name="Today Pos", acc_id=acc_active,
        sent_at=today_iso, rec_status="replied", last_from_peer=0,
        last_msg_at=iso(today_dt + timedelta(minutes=30)),
        reply_text="Да, интересно, давай созвонимся!", reply_at=today_iso,
        ai_intent="hot_positive",
    )
    # 3. Sent today, replied question (still unanswered on active!)
    add_contact(
        peer_id=4003, username="today_q_unanswered", name="Today Q", acc_id=acc_active,
        sent_at=today_iso, rec_status="replied", last_from_peer=1,
        reply_text="Сколько стоит пилот?", reply_at=today_iso,
        ai_intent="pricing_question",
    )
    # 4. Sent today, replied negative (already answered)
    add_contact(
        peer_id=4004, username="today_neg_answered", name="Today Neg", acc_id=acc_active,
        sent_at=today_iso, rec_status="replied", last_from_peer=0,
        last_msg_at=iso(today_dt + timedelta(minutes=25)),
        reply_text="No thanks, not interested", reply_at=today_iso,
        ai_intent="not_interested",
    )
    # Closed won lead with last_from_peer=1 (MUST be excluded from unanswered!)
    add_contact(
        peer_id=4005, username="closed_won_peer", name="Closed Won", acc_id=acc_active,
        sent_at=d15_iso, rec_status="replied", lead_status="won", last_from_peer=1,
        reply_text="Signed the contract!", reply_at=d15_iso,
        ai_intent="hot_positive",
    )
    # Personal non-CRM dialog with last_from_peer=1 (MUST be excluded from metrics & unanswered!)
    p_dlg = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title, is_group,
                unread_count, last_message_at, last_message_preview, last_from_peer,
                lead_id, created_at, updated_at
            ) VALUES (?, 'user', 99999, 'personal_friend', 'Friend', 0, 1, ?, 'Dinner tonight?', 1, NULL, ?, ?)
            """,
            (acc_active, today_iso, today_iso, today_iso),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) "
        "VALUES (?, 999991, 'in', 'Dinner tonight?', ?, ?, ?)",
        (p_dlg, today_iso, today_iso, today_iso),
    )

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('bot_token', '123456:FAKE_TOKEN', ?)",
        (today_iso,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('bot_chat_id', '777888999', ?)",
        (today_iso,),
    )
    conn.commit()

    return {
        "now_iso": today_iso,
        "acc_active": acc_active,
        "acc_frozen": acc_frozen,
        "acc_unauth": acc_unauth,
        "acc_banned": acc_banned,
    }


def test_normalize_period_rejects_all_time():
    assert normalize_outreach_report_period("1d") == "1d"
    assert normalize_outreach_report_period("day") == "1d"
    assert normalize_outreach_report_period("день") == "1d"
    assert normalize_outreach_report_period("7d") == "7d"
    assert normalize_outreach_report_period("week") == "7d"
    assert normalize_outreach_report_period("неделя") == "7d"
    for bad in ("all", "all_time", "all-time", "alltime", "за всё время", "30d", "90d"):
        with pytest.raises(ValueError, match="all-time отключён"):
            normalize_outreach_report_period(bad)


def test_period_isolation_1d_7d_and_unanswered_by_account(tmp_path):
    conn = connect(tmp_path / "period_reports.db")
    init_db(conn)
    ensure_funnel_columns(conn)
    ensure_ai_inbox_columns(conn)
    fx = _seed_period_report_fixture(conn)

    # --- 1d report ---
    rep_1d = compute_outreach_period_report(conn, period="1d", now=fx["now_iso"])
    assert rep_1d["period"] == "1d"
    assert rep_1d["start_date"] == "2026-12-22"
    assert rep_1d["end_date"] == "2026-12-22"
    # Sent today: 4001, 4002, 4003, 4004 (old_sent_replied_today=2004 excluded!)
    assert rep_1d["metrics"]["sent"] == 4
    # Replied today: 2004 (pos), 4002 (pos), 4003 (q), 4004 (neg); bumped old_pos_bumped=2001 excluded!
    assert rep_1d["metrics"]["replied"] == 4
    assert rep_1d["metrics"]["positive"] == 2
    assert rep_1d["metrics"]["questions"] == 1
    assert rep_1d["metrics"]["negative"] == 1
    assert (
        rep_1d["metrics"]["positive"]
        + rep_1d["metrics"]["questions"]
        + rep_1d["metrics"]["negative"]
        == rep_1d["metrics"]["replied"]
    )
    assert "total_base" not in rep_1d["metrics"]
    assert "contacted" not in rep_1d["metrics"]

    # --- 7d report ---
    rep_7d = compute_outreach_period_report(conn, period="7d", now=fx["now_iso"])
    assert rep_7d["period"] == "7d"
    assert rep_7d["start_date"] == "2026-12-16"
    assert rep_7d["end_date"] == "2026-12-22"
    # Sent 7d: 3 from d3 (3001, 3002, 3003) + 4 from today (4001..4004) = 7
    assert rep_7d["metrics"]["sent"] == 7
    # Replied 7d: 4 today + 2 from d3 (3002 pos, 3003 neg) = 6 (15d & 12d replies excluded!)
    assert rep_7d["metrics"]["replied"] == 6
    assert rep_7d["metrics"]["positive"] == 3
    assert rep_7d["metrics"]["questions"] == 1
    assert rep_7d["metrics"]["negative"] == 2
    assert (
        rep_7d["metrics"]["positive"]
        + rep_7d["metrics"]["questions"]
        + rep_7d["metrics"]["negative"]
        == rep_7d["metrics"]["replied"]
    )

    # --- Live unanswered dialogs by account (includes frozen & dropped, excludes personal & won) ---
    un = rep_1d["unanswered"]
    assert un == rep_7d["unanswered"]
    assert un["total"] == 5
    assert un["on_active_accounts"] == 2
    assert un["on_dropped_accounts"] == 3
    assert un["on_frozen_accounts"] == 2
    assert un["dropped_accounts_with_unanswered"] == 2
    assert un["frozen_accounts_with_unanswered"] == 1

    by_handle = {a["handle"]: a for a in un["by_account"]}
    assert set(by_handle) == {"@active_sender", "@frozen_sender", "@dropped_sender"}
    assert by_handle["@active_sender"]["unanswered_count"] == 2
    assert by_handle["@active_sender"]["is_dropped"] is False
    assert by_handle["@frozen_sender"]["unanswered_count"] == 2
    assert by_handle["@frozen_sender"]["is_frozen"] is True
    assert by_handle["@frozen_sender"]["is_dropped"] is True
    assert by_handle["@dropped_sender"]["unanswered_count"] == 1
    assert by_handle["@dropped_sender"]["is_dropped"] is True
    assert by_handle["@dropped_sender"]["is_frozen"] is False

    dropped_handles = {a["handle"]: a for a in rep_1d["dropped_accounts"]}
    assert set(dropped_handles) == {"@frozen_sender", "@dropped_sender", "@banned_zero"}
    assert dropped_handles["@banned_zero"]["unanswered_count"] == 0

    # Text formatter check: zero all-time phrases, shows metrics & account statuses
    text = format_outreach_period_report(rep_7d)
    low_text = text.lower()
    assert "отправлено: 7" in low_text
    assert "ответов: 6" in low_text
    assert "позитив: 3" in low_text
    assert "вопросы: 1" in low_text
    assert "негатив: 2" in low_text
    assert "@active_sender" in text
    assert "@frozen_sender" in text
    assert "frozen" in low_text
    assert "@dropped_sender" in text
    assert "unauthorized" in low_text
    assert "@banned_zero" in text
    assert "personal_friend" not in text
    assert "closed_won_peer" not in text
    for forbidden in ("за всё время", "за все время", "all-time", "all_time", "в базе"):
        assert forbidden not in low_text

    # Rejected period raises ValueError
    with pytest.raises(ValueError):
        compute_outreach_period_report(conn, period="all", now=fx["now_iso"])


def test_http_tg_sender_mcp_and_summary_budget(tmp_path):
    conn = connect(tmp_path / "period_api.db")
    init_db(conn)
    ensure_funnel_columns(conn)
    ensure_ai_inbox_columns(conn)
    fx = _seed_period_report_fixture(conn)

    sent_payloads: list[dict] = []

    def fake_opener(req, timeout=15):
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return _MockTelegramResp({"ok": True, "result": {"message_id": 555}})

    app = create_app(conn=conn, gateway=None)
    app.state.digest_opener = fake_opener

    with TestClient(app) as client:
        # GET /api/analytics/outreach-report
        r1 = client.get("/api/analytics/outreach-report", params={"period": "1d"})
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["ok"] is True and d1["period"] == "1d"
        assert "report" in d1 and "text" in d1

        r7 = client.get("/api/analytics/outreach-report", params={"period": "7d"})
        assert r7.status_code == 200
        assert r7.json()["period"] == "7d"

        r_all = client.get("/api/analytics/outreach-report", params={"period": "all"})
        assert r_all.status_code == 400

        # POST /api/digest/outreach-report
        rs = client.post("/api/digest/outreach-report", json={"period": "7d", "title": "Тест неделя"})
        assert rs.status_code == 200
        assert rs.json()["ok"] is True
        assert len(sent_payloads) == 1
        assert sent_payloads[0]["chat_id"] == "777888999"
        assert "Тест неделя" in sent_payloads[0]["text"]
        assert "@frozen_sender" in sent_payloads[0]["text"]
        assert "за всё время" not in sent_payloads[0]["text"].lower()

        rs_bad = client.post("/api/digest/outreach-report", json={"period": "all"})
        assert rs_bad.status_code == 400

    # Direct helper send check with explicit now
    sent_direct = send_outreach_period_report(conn, period="1d", opener=fake_opener, now=fx["now_iso"])
    assert sent_direct["ok"] is True and sent_direct["period"] == "1d"
    assert sent_direct["report"]["metrics"]["sent"] == 4

    # MCP tool checks
    mcp_7d = handle_jsonrpc_message(
        conn,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "get_outreach_period_report", "arguments": {"period": "7d"}},
        },
    )
    assert isinstance(mcp_7d, dict) and not mcp_7d.get("result", {}).get("isError")
    mcp_payload = json.loads(mcp_7d["result"]["content"][0]["text"])
    assert mcp_payload["period"] == "7d"
    assert "unanswered" in mcp_payload["report"]

    mcp_all = handle_jsonrpc_message(
        conn,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "get_outreach_period_report", "arguments": {"period": "all"}},
        },
    )
    assert isinstance(mcp_all, dict) and mcp_all.get("result", {}).get("isError") is True

    # get_analytics_summary(period='1d') includes outreach_period & stays <=60KB
    summary_1d = get_analytics_summary(conn, period="1d")
    assert summary_1d["period"] == "1d"
    assert summary_1d["outreach_period"]["period"] == "1d"
    assert summary_1d["deep_outreach"]["summary"]["waiting_on_frozen_accounts"] == 2
    assert len(json.dumps(summary_1d, ensure_ascii=False).encode("utf-8")) <= 60 * 1024

    # build_outreach_period_report rejects invalid period
    with pytest.raises(ValueError):
        build_outreach_period_report(conn, period="all_time")
    with pytest.raises(ValueError):
        build_outreach_period_report(conn, period="")


def test_skeptic_regressions_no_leak_dedup_and_fresh_sentiment(tmp_path):
    from app.digest import _format_account_status_badge

    conn = connect(tmp_path / "skeptic_regressions.db")
    init_db(conn)
    ensure_funnel_columns(conn)
    ensure_ai_inbox_columns(conn)

    now_dt = datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc)
    today_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S")
    d2_iso = (now_dt - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")
    d15_iso = (now_dt - timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%S")

    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, telegram_user_id, telegram_username, telegram_name,
                session_path, status, health, daily_limit, sent_today, sent_date,
                created_at, updated_at
            ) VALUES ('+79005550001', 5001, 'main_acc', 'Main', 'm1.session', 'connected', 'active', 20, 1, ?, ?, ?)
            """,
            (today_iso[:10], d15_iso, today_iso),
        ).lastrowid
    )
    camp_id = int(
        conn.execute(
            "INSERT INTO campaigns (name, account_id, account_ids_json, daily_limit, status, created_at, updated_at) "
            "VALUES ('SoftUGC — Reg Test', ?, ?, 20, 'running', ?, ?)",
            (acc_id, json.dumps([acc_id]), d15_iso, today_iso),
        ).lastrowid
    )

    # 1. Old replied recipient WITHOUT dialog whose updated_at was bumped today -> MUST NOT leak!
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, assigned_account_id, sent_account_id,
            telegram_user_id, username, name, step1_text, current_step, status,
            last_sent_at, extra_json, created_at, updated_at
        ) VALUES (?, NULL, ?, ?, 6001, 'ghost_old_replied', 'Ghost Old', 'Hi', 1, 'replied', ?, ?, ?, ?)
        """,
        (camp_id, acc_id, acc_id, d15_iso, json.dumps({"reply_intent": "positive_interested"}), d15_iso, today_iso),
    )

    # 2. Manual/inbound CRM lead NOT in campaign_recipients -> MUST NOT inflate outreach replied!
    inbound_lead = create_lead(
        conn, name="Inbound Only", username="inbound_only", telegram_user_id=6002, status="talking", account_id=acc_id
    )
    in_dlg = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title, is_group,
                unread_count, last_message_at, last_message_preview, last_from_peer,
                lead_id, created_at, updated_at
            ) VALUES (?, 'user', 6002, 'inbound_only', 'Inbound Only', 0, 1, ?, 'Hi from inbound!', 1, ?, ?, ?)
            """,
            (acc_id, today_iso, inbound_lead["id"], today_iso, today_iso),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) "
        "VALUES (?, 60021, 'in', 'Hi from inbound!', ?, ?, ?)",
        (in_dlg, today_iso, today_iso, today_iso),
    )

    # 3. Outreach lead replying on TWO separate days in 7d, with stale extra_intent='neutral_or_question'
    #    and fresh refusal text TODAY -> counted ONCE, classified as 'negative', daily sum matches!
    lead_multi = create_lead(
        conn, name="Multi Day", username="multi_day_refusal", telegram_user_id=6003, status="talking", account_id=acc_id
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, assigned_account_id, sent_account_id,
            telegram_user_id, username, name, step1_text, current_step, status,
            last_sent_at, extra_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 6003, 'multi_day_refusal', 'Multi Day', 'Hey!', 1, 'replied', ?, ?, ?, ?)
        """,
        (camp_id, lead_multi["id"], acc_id, acc_id, d2_iso, json.dumps({"reply_intent": "neutral_or_question"}), d2_iso, today_iso),
    )
    md_dlg = int(
        conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title, is_group,
                unread_count, last_message_at, last_message_preview, last_from_peer,
                lead_id, created_at, updated_at
            ) VALUES (?, 'user', 6003, 'multi_day_refusal', 'Multi Day', 0, 1, ?, 'Не интересно, не пишите', 1, ?, ?, ?)
            """,
            (acc_id, today_iso, lead_multi["id"], d2_iso, today_iso),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES "
        "(?, 60031, 'out', 'Hey!', ?, ?, ?), "
        "(?, 60032, 'in', 'What is this?', ?, ?, ?), "
        "(?, 60033, 'in', 'Не интересно, не пишите', ?, ?, ?)",
        (md_dlg, d2_iso, d2_iso, d2_iso, md_dlg, d2_iso, d2_iso, d2_iso, md_dlg, today_iso, today_iso, today_iso),
    )
    conn.commit()

    rep_7d = compute_outreach_period_report(conn, period="7d", now=today_iso)
    assert rep_7d["metrics"]["sent"] == 1
    assert rep_7d["metrics"]["replied"] == 1
    assert rep_7d["metrics"]["negative"] == 1
    assert rep_7d["metrics"]["questions"] == 0
    assert rep_7d["metrics"]["positive"] == 0
    assert sum(d["replied"] for d in rep_7d["daily_breakdown"]) == rep_7d["metrics"]["replied"] == 1

    # Empty period string MUST return 400 (never silently coerce to '7d')
    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        assert client.get("/api/analytics/outreach-report", params={"period": ""}).status_code == 400
        assert client.post("/api/digest/outreach-report", json={"period": ""}).status_code == 400

    # Badge guard: status='error', health='active', is_dropped=True must NOT render 'active'
    badge = _format_account_status_badge("active", "error", True)
    assert "active" not in badge.lower()
    assert "error" in badge.lower()

