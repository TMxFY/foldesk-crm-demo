from datetime import datetime, timedelta, timezone
import json

from fastapi.testclient import TestClient

from app.analytics import get_leadgen_daily_analytics
from app.db import (
    connect,
    init_db,
    record_enrichment_ledger_entry,
    utc_now,
    utc_today,
)
from app.leads import create_lead
from app.main import create_app


def _day_offset(days_ago: int) -> str:
    dt = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%d")


def test_leadgen_daily_analytics_empty_db(tmp_path):
    conn = connect(tmp_path / "crm_empty.db")
    init_db(conn)
    app = create_app(conn=conn, gateway=None)

    with TestClient(app) as client:
        resp7 = client.get("/api/analytics/leadgen-daily?period=7d")
        assert resp7.status_code == 200
        data7 = resp7.json()
        assert data7["period"] == "7d"
        assert data7["spend_today_usd"] == 0.0
        assert data7["spend_period_usd"] == 0.0
        assert data7["leads_today"] == 0
        assert data7["leads_period"] == 0
        assert data7["cpl_today_usd"] is None
        assert data7["cpl_period_usd"] is None
        assert data7["replies_today"] == 0
        assert data7["replies_period"] == 0
        assert data7["unread_waiting_count"] == 0
        assert data7["all_waiting_count"] == 0
        assert data7["search_calls_today"] == 0
        assert data7["search_calls_period"] == 0
        assert data7["by_endpoint_period"] == []
        assert data7["last_active_day"] is None
        assert len(data7["daily_series"]) == 7

        resp_all = client.get("/api/analytics/leadgen-daily?period=all")
        assert resp_all.status_code == 200
        assert len(resp_all.json()["daily_series"]) >= 14


def test_leadgen_daily_analytics_populated_spend_leads_and_replies(tmp_path):
    conn = connect(tmp_path / "crm_pop.db")
    init_db(conn)
    today = utc_today()
    day_3d = _day_offset(3)
    day_45d = _day_offset(45)
    now_iso = utc_now()

    # Enrichment ledger entries: today ($1.50), 3d ago ($2.00), 45d ago ($5.00)
    record_enrichment_ledger_entry(
        conn,
        day=today,
        provider="treg",
        endpoint="treg.apollo.search",
        lead_key="lead1",
        cost_usd=1.0,
        hit=1,
    )
    record_enrichment_ledger_entry(
        conn,
        day=today,
        provider="monid",
        endpoint="monid.lookup",
        lead_key="lead2",
        cost_usd=0.5,
        hit=0,
    )
    record_enrichment_ledger_entry(
        conn,
        day=day_3d,
        provider="treg",
        endpoint="treg.apollo.search",
        lead_key="lead3",
        cost_usd=2.0,
        hit=1,
    )
    record_enrichment_ledger_entry(
        conn,
        day=day_45d,
        provider="treg",
        endpoint="treg.apollo.search",
        lead_key="lead4",
        cost_usd=5.0,
        hit=1,
    )

    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES (?, ?, ?)",
        (
            "budget_guard_last_state",
            json.dumps(
                {
                    "day": today,
                    "treg_balance_usd": 12.34,
                    "monid_balance_usd": 4.5,
                    "paid_allowed": True,
                    "stop_reason": "",
                    "updated_at": now_iso,
                }
            ),
            now_iso,
        ),
    )

    # Create leads across dates (2 today: 1 TG, 1 email-only; 1 at 3d TG; 1 at 45d TG)
    l_today_tg = create_lead(conn, name="Alpha TG", username="alphatg_lead")
    l_today_email = create_lead(conn, name="Beta Web", email="beta@example.com")
    l_3d = create_lead(conn, name="Gamma 3d", username="gamma3d_lead")
    l_45d = create_lead(conn, name="Delta 45d", username="delta45d_lead")
    conn.execute("UPDATE leads SET created_at = ? WHERE id IN (?, ?)", (f"{today}T10:00:00", l_today_tg["id"], l_today_email["id"]))
    conn.execute("UPDATE leads SET created_at = ? WHERE id = ?", (f"{day_3d}T10:00:00", l_3d["id"]))
    conn.execute("UPDATE leads SET created_at = ? WHERE id = ?", (f"{day_45d}T10:00:00", l_45d["id"]))

    # Create connected account + 3 eligible CRM dialogs (1 unread waiting, 1 read waiting, 1 archived unread waiting)
    acc_id = conn.execute(
        """
        INSERT INTO accounts (phone, session_path, status, health, telegram_user_id, telegram_username, created_at)
        VALUES ('+31600000001', 's1.session', 'connected', 'active', 9001, 'sender_one', ?)
        """,
        (now_iso,),
    ).lastrowid

    def _ins_dlg(peer_id: int, username: str, lead_id: int, unread: int, last_from_peer: int, archived: int, last_at: str) -> int:
        return conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title, is_group,
                unread_count, last_message_at, last_message_preview, last_from_peer,
                lead_id, provider, archived, created_at, updated_at
            ) VALUES (?, 'user', ?, ?, ?, 0, ?, ?, 'Hi!', ?, ?, 'telegram', ?, ?, ?)
            """,
            (acc_id, peer_id, username, username, unread, last_at, last_from_peer, lead_id, archived, now_iso, now_iso),
        ).lastrowid

    d_unread = _ins_dlg(1001, "alphatg_lead", l_today_tg["id"], 2, 1, 0, f"{today}T11:00:00")
    d_read_wait = _ins_dlg(1002, "gamma3d_lead", l_3d["id"], 0, 1, 0, f"{day_3d}T12:00:00")
    d_arch = _ins_dlg(1003, "delta45d_lead", l_45d["id"], 1, 1, 1, f"{day_45d}T12:00:00")

    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 11, 'in', 'Hello today', ?, ?, ?)
        """,
        (d_unread, f"{today}T11:00:00", now_iso, now_iso),
    )
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 12, 'in', 'Second msg today same dlg', ?, ?, ?)
        """,
        (d_unread, f"{today}T11:05:00", now_iso, now_iso),
    )
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 21, 'in', 'Reply 3d ago', ?, ?, ?)
        """,
        (d_read_wait, f"{day_3d}T12:00:00", now_iso, now_iso),
    )
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 31, 'in', 'Reply 45d ago', ?, ?, ?)
        """,
        (d_arch, f"{day_45d}T12:00:00", now_iso, now_iso),
    )
    conn.commit()

    res_7d = get_leadgen_daily_analytics(conn, period="7d")
    assert res_7d["spend_today_usd"] == 1.5
    assert res_7d["spend_period_usd"] == 3.5
    assert [p["provider"] for p in res_7d["by_provider_today"]] == ["treg", "monid"]
    assert res_7d["balances"]["treg_usd"] == 12.34
    assert res_7d["balances"]["monid_usd"] == 4.5
    assert res_7d["balances"]["paid_allowed"] is True
    assert res_7d["leads_today"] == 2
    assert res_7d["leads_today_tg_ready"] == 1
    assert res_7d["leads_period"] == 3
    assert res_7d["leads_period_tg_ready"] == 2
    assert res_7d["total_leads_crm"] == 4
    assert res_7d["cpl_today_usd"] == 0.75
    assert round(res_7d["cpl_period_usd"], 4) == round(3.5 / 3, 4)
    assert res_7d["replies_today"] == 1
    assert res_7d["replies_period"] == 2
    assert res_7d["unread_waiting_count"] == 1
    assert res_7d["unread_waiting_count"] <= res_7d["all_waiting_count"]
    assert len(res_7d["daily_series"]) == 7
    assert res_7d["search_calls_today"] == 2
    assert res_7d["search_hits_today"] == 1
    assert res_7d["search_calls_period"] == 3
    assert res_7d["search_hits_period"] == 2
    assert res_7d["active_spend_days_period"] == 2
    assert res_7d["avg_spend_per_active_day_usd"] == 1.75
    assert res_7d["active_lead_days_period"] == 2
    assert res_7d["avg_leads_per_active_day"] == 1.5
    assert res_7d["last_active_day"]["date"] == today
    assert len(res_7d["by_endpoint_period"]) == 2
    assert res_7d["by_endpoint_period"][0]["endpoint"] == "treg.apollo.search"
    assert res_7d["by_endpoint_period"][0]["cost_usd"] == 3.0
    today_row = next(r for r in res_7d["daily_series"] if r["date"] == today)
    assert today_row["spend_treg_usd"] == 1.0
    assert today_row["spend_monid_usd"] == 0.5
    assert today_row["search_calls"] == 2
    assert today_row["cpl_usd"] == 0.75

    res_all = get_leadgen_daily_analytics(conn, period="all")
    assert res_all["spend_period_usd"] == 8.5
    assert res_all["leads_period"] == 4
    assert res_all["replies_period"] == 3
    assert len(res_all["daily_series"]) <= 90

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        r = client.get("/api/analytics/leadgen-daily?period=30d")
        assert r.status_code == 200
        assert r.json()["spend_today_usd"] == 1.5
