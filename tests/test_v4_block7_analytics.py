from fastapi.testclient import TestClient

from app.db import connect, init_db, utc_now, utc_today
from app.main import create_app


def test_analytics_summary_empty_db_edge_case(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        resp = client.get("/api/analytics/summary")
        assert resp.status_code == 200
        data = resp.json()

        assert data["pipeline_value"] == 0
        assert data["won_value"] == 0
        assert data["lost_value"] == 0
        assert data["total_value"] == 0
        assert data["win_rate_pct"] == 0.0
        assert data["reply_rate_pct"] == 0.0

        funnel = data["funnel"]
        assert funnel["total_leads"] == 0
        assert funnel["active_leads"] == 0
        assert funnel["won_leads"] == 0
        assert funnel["lost_leads"] == 0
        assert funnel["closed_win_rate_pct"] == 0.0
        assert len(funnel["stages"]) >= 5
        assert all(s["count"] == 0 and s["amount"] == 0 for s in funnel["stages"])
        assert all(c["rate_pct"] == 0.0 for c in funnel["conversions"])

        outreach = data["outreach"]
        assert outreach["total_campaigns"] == 0
        assert outreach["total_recipients"] == 0
        assert outreach["sent"] == 0
        assert outreach["replied"] == 0
        assert outreach["reply_rate_pct"] == 0.0
        assert outreach["campaigns"] == []

        accounts = data["accounts"]
        assert accounts["total_accounts"] == 0
        assert accounts["connected_accounts"] == 0
        assert accounts["sent_today"] == 0
        assert accounts["daily_limit"] == 0
        assert accounts["utilization_pct"] == 0.0
        assert accounts["items"] == []


def test_analytics_summary_with_demo_seed(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    now = utc_now()
    today = utc_today()
    conn.executemany(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, health, provider,
            telegram_user_id, telegram_username, telegram_name,
            daily_limit, sent_today, sent_date, created_at, updated_at
        ) VALUES (?, ?, ?, 'connected', 'active', 'telegram', ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (1, "+79995550101", "data/sessions/1.session", 9101, "tim_acc", "Tim", 20, 7, today, now, now),
            (2, "+79995550102", "data/sessions/2.session", 9102, "acc_2", "Acc 2", 10, 4, today, now, now),
            (3, "+79995550103", "data/sessions/3.session", 9103, "acc_3", "Acc 3", 15, 3, today, now, now),
            (4, "+79990007788", "data/sessions/4.session", 9104, "acc_4", "Acc 4", 25, 5, today, now, now),
        ],
    )
    conn.executemany(
        """
        INSERT INTO leads (account_id, name, username, status, amount, created_at, updated_at)
        VALUES (1, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("New 1", "new_1", "new", 2000, now, now),
            ("New 2", "new_2", "new", 2400, now, now),
            ("New 3", "new_3", "new", 2400, now, now),
            ("Talk 1", "talk_1", "talking", 3000, now, now),
            ("Talk 2", "talk_2", "talking", 3200, now, now),
            ("Talk 3", "talk_3", "talking", 3000, now, now),
            ("Wait 1", "wait_1", "waiting", 2000, now, now),
            ("Wait 2", "wait_2", "waiting", 2000, now, now),
            ("Wait 3", "wait_3", "waiting", 1850, now, now),
            ("Won 1", "won_1", "won", 4500, now, now),
            ("Lost 1", "lost_1", "lost", 1500, now, now),
        ],
    )
    conn.executemany(
        "INSERT INTO campaigns (id, name, account_id, account_ids_json, daily_limit, status, created_at, updated_at) VALUES (?, ?, 1, '[1,2,3,4]', 40, ?, ?, ?)",
        [(1, "SoftUGC — Active", "running", now, now), (2, "SoftUGC — Paused", "paused", now, now)],
    )
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, step1_text,
            current_step, status, assigned_account_id, sent_account_id, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'Hey founder', 1, ?, 1, 1, ?, ?, ?)
        """,
        [
            (1, 50001, "r1", "R1", "replied", now, now, now),
            (1, 50002, "r2", "R2", "replied", now, now, now),
            (1, 50003, "r3", "R3", "in_progress", now, now, now),
            (1, 50004, "r4", "R4", "completed", now, now, now),
            (2, 50005, "r5", "R5", "in_progress", now, now, now),
            (2, 50006, "r6", "R6", "completed", now, now, now),
        ],
    )
    for idx in range(1, 7):
        conn.execute(
            "INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, last_from_peer, last_message_at, created_at, updated_at) VALUES (1, 'user', ?, ?, ?, 1, ?, ?, ?)",
            (70000 + idx, f"dlg_{idx}", f"Dlg {idx}", now, now, now),
        )
    for idx in range(1, 4):
        conn.execute(
            "INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, last_from_peer, last_message_at, created_at, updated_at) VALUES (4, 'user', ?, ?, ?, 1, ?, ?, ?)",
            (60000 + idx, f"d4_{idx}", f"D4 {idx}", now, now, now),
        )
    conn.commit()

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        resp = client.get("/api/analytics/summary")
        assert resp.status_code == 200
        data = resp.json()

        # 1. Funnel & Money
        funnel = data["funnel"]
        assert funnel["total_leads"] == 11
        assert funnel["active_leads"] == 9
        assert funnel["won_leads"] == 1
        assert funnel["lost_leads"] == 1
        assert funnel["pipeline_value"] == 21850
        assert funnel["won_value"] == 4500
        assert funnel["lost_value"] == 1500
        assert funnel["total_value"] == 27850
        assert funnel["win_rate_pct"] == 9.1
        assert funnel["closed_win_rate_pct"] == 50.0

        by_stage = funnel["by_stage"]
        assert by_stage["new"]["count"] == 3
        assert by_stage["new"]["amount"] == 6800
        assert by_stage["talking"]["count"] == 3
        assert by_stage["talking"]["amount"] == 9200
        assert by_stage["waiting"]["count"] == 3
        assert by_stage["waiting"]["amount"] == 5850
        assert by_stage["won"]["count"] == 1
        assert by_stage["won"]["amount"] == 4500
        assert by_stage["lost"]["count"] == 1
        assert by_stage["lost"]["amount"] == 1500

        conv_rates = funnel["conversion_rates"]
        assert conv_rates["new_to_talking_pct"] == 63.6
        assert conv_rates["talking_to_waiting_pct"] == 57.1
        assert conv_rates["waiting_to_won_pct"] == 25.0

        # 2. Outreach KPIs
        outreach = data["outreach"]
        assert outreach["total_campaigns"] == 2
        assert outreach["running_campaigns"] == 1
        assert outreach["total_recipients"] >= 6
        assert outreach["sent"] == (
            outreach["in_progress"] + outreach["completed"] + outreach["replied"]
        )
        assert outreach["replied"] >= 2
        assert outreach["reply_rate_pct"] > 0
        assert len(outreach["campaigns"]) == 2
        for camp in outreach["campaigns"]:
            assert camp["sent"] == camp["in_progress"] + camp["completed"] + camp["replied"]
            expected_rate = (
                round((camp["replied"] / camp["sent"]) * 100, 1)
                if camp["sent"] > 0
                else 0.0
            )
            assert camp["reply_rate_pct"] == expected_rate

        # 3. Accounts Efficiency & Health
        accounts = data["accounts"]
        assert accounts["total_accounts"] == 4
        assert accounts["connected_accounts"] == 4
        assert accounts["sent_today"] == 19  # 7 + 4 + 3 + 5
        assert accounts["daily_limit"] == 70  # 20 + 10 + 15 + 25
        assert accounts["utilization_pct"] == 27.1
        assert accounts["by_health"]["active"] == 4
        assert accounts["total_dialogs"] == 9
        assert accounts["total_replies"] >= 9

        items_by_phone = {a["phone"]: a for a in accounts["items"]}
        tim_acc = items_by_phone["+79995550101"]
        assert tim_acc["sent_today"] == 7
        assert tim_acc["daily_limit"] == 20
        assert tim_acc["dialogs_count"] == 6
        assert tim_acc["replies_count"] >= 6
        assert tim_acc["health"] == "active"

        acc_4 = items_by_phone["+79990007788"]
        assert acc_4["provider"] == "telegram"
        assert acc_4["sent_today"] == 5
        assert acc_4["daily_limit"] == 25
        assert acc_4["dialogs_count"] == 3
        assert acc_4["replies_count"] >= 2


def test_analytics_custom_health_stale_sent_date_and_ui_elements(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    now = utc_now()
    today = utc_today()

    # Ensure leads.amount column works if present or added
    have_cols = {row[1] for row in conn.execute("PRAGMA table_info(leads)")}
    if "amount" not in have_cols:
        conn.execute("ALTER TABLE leads ADD COLUMN amount INTEGER NOT NULL DEFAULT 0")

    # Insert accounts with varied health and stale vs today sent_date
    conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_username, telegram_name,
            created_at, health, daily_limit, sent_today, sent_date
        ) VALUES
            ('+79001110001', 'data/sessions/a1.session', 'connected', 'acc_active', 'Active Acc', ?, 'active', 50, 25, ?),
            ('+79001110002', 'data/sessions/a2.session', 'connected', 'acc_stale', 'Stale Date Acc', ?, 'offline', 30, 19, '2020-01-01'),
            ('+79001110003', 'data/sessions/a3.session', 'error', 'acc_banned', 'Banned Acc', ?, 'banned', 20, 5, ?)
        """,
        (now, today, now, now, today),
    )
    conn.execute(
        """
        INSERT INTO leads (name, username, status, amount, created_at, updated_at)
        VALUES
            ('Deal A', 'deal_a', 'new', 1000, ?, ?),
            ('Deal B', 'deal_b', 'talking', 3000, ?, ?),
            ('Deal C', 'deal_c', 'won', 6000, ?, ?)
        """,
        (now, now, now, now, now, now),
    )
    conn.commit()

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        summary = client.get("/api/analytics/summary").json()
        assert summary["pipeline_value"] == 4000
        assert summary["won_value"] == 6000
        assert summary["total_value"] == 10000
        assert summary["win_rate_pct"] == 33.3
        assert summary["funnel"]["closed_win_rate_pct"] == 100.0

        accs = summary["accounts"]
        assert accs["total_accounts"] == 3
        assert accs["connected_accounts"] == 2
        # Stale sent_date ('2020-01-01') resets sent_today to 0
        items_map = {a["phone"]: a for a in accs["items"]}
        assert items_map["+79001110001"]["sent_today"] == 25
        assert items_map["+79001110001"]["utilization_pct"] == 50.0
        assert items_map["+79001110002"]["sent_today"] == 0
        assert items_map["+79001110003"]["health"] == "banned"
        assert accs["by_health"]["active"] == 1
        assert accs["by_health"]["offline"] == 1
        assert accs["by_health"]["banned"] == 1

        index_html = client.get("/").text
        assert 'id="analytics"' in index_html
        assert 'id="pipeline-analytics-bar"' in index_html
        assert 'id="stat-pipeline-value"' in index_html
        assert 'id="stat-won-value"' in index_html


def test_account_reply_rate_is_zero_when_campaign_sent_is_zero(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    now = utc_now()
    today = utc_today()

    conn.execute(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, telegram_username, telegram_name,
            created_at, health, daily_limit, sent_today, sent_date
        ) VALUES
            (1, '+79001110011', 'data/sessions/a1.session', 'connected', 'anna_softugc', 'Anna', ?, 'active', 25, 7, ?)
        """,
        (now, today),
    )
    conn.execute(
        """
        INSERT INTO dialogs (id, account_id, peer_type, peer_id, username, title, last_from_peer, unread_count, last_message_at, created_at, updated_at)
        VALUES
            (10, 1, 'user', 9001, 'lead1', 'Lead 1', 1, 0, ?, ?, ?),
            (11, 1, 'user', 9002, 'lead2', 'Lead 2', 0, 0, ?, ?, ?),
            (12, 1, 'user', 9003, 'lead3', 'Lead 3', 0, 0, ?, ?, ?),
            (13, 1, 'user', 9004, 'lead4', 'Lead 4', 0, 0, ?, ?, ?)
        """,
        (now, now, now, now, now, now, now, now, now, now, now, now),
    )
    conn.commit()

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        summary = client.get("/api/analytics/summary").json()
        items = summary["accounts"]["items"]
        assert len(items) == 1
        anna = items[0]
        assert anna["campaign_sent_count"] == 0
        assert anna["campaign_replied_count"] == 0
        assert anna["reply_rate_pct"] == 0.0
