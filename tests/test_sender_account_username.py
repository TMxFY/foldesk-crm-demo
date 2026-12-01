import csv
import io
import json

from fastapi.testclient import TestClient

from app.db import connect, init_db, utc_now
from app.main import create_app
from app.telegram_gateway import FakeGateway


def _seed_same_name_accounts(conn):
    now = utc_now()
    c1 = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at,
            health, updated_at, daily_limit, sent_today, provider
        ) VALUES ('+998336999642', 'data/sessions/demo_saabath.session', 'connected', 910001, 'saabath', 'Roman Saburov', ?, 'active', ?, 20, 0, 'telegram')
        """,
        (now, now),
    )
    acc1_id = c1.lastrowid
    c2 = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at,
            health, updated_at, daily_limit, sent_today, provider
        ) VALUES ('+79026275254', 'data/sessions/demo_saburowe.session', 'connected', 910002, 'saburowe', 'Roman Saburov', ?, 'active', ?, 20, 0, 'telegram')
        """,
        (now, now),
    )
    acc2_id = c2.lastrowid
    c3 = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at,
            health, updated_at, daily_limit, sent_today, provider
        ) VALUES ('+79990007788', 'data/sessions/demo_wa.session', 'connected', NULL, NULL, 'Roman Saburov WA', ?, 'active', ?, 20, 0, 'whatsapp')
        """,
        (now, now),
    )
    wa_id = c3.lastrowid
    conn.commit()
    return acc1_id, acc2_id, wa_id


def test_sender_account_username_distinguishes_same_name_accounts(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    now = utc_now()
    acc1_id, acc2_id, wa_id = _seed_same_name_accounts(conn)

    # Lead 1: sent via acc1 (@saabath), leads.account_id intentionally stale/different (acc2)
    l1 = conn.execute(
        """
        INSERT INTO leads (
            account_id, telegram_user_id, username, name, status, created_at, updated_at, provider
        ) VALUES (?, 820001, 'lead_one', 'Lead One', 'waiting', ?, ?, 'telegram')
        """,
        (acc2_id, now, now),
    ).lastrowid
    d1 = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, created_at, updated_at
        ) VALUES (?, 'user', 820001, 'lead_one', 'Lead One', 'telegram', 0, 0, ?, 'Привет от saabath', 0, 0, ?, ?, ?)
        """,
        (acc1_id, now, l1, now, now),
    ).lastrowid
    conn.execute("UPDATE leads SET dialog_id = ? WHERE id = ?", (d1, l1))
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (?, 5001, 'out', 'Привет от saabath', ?, ?, ?)
        """,
        (d1, now, now, now),
    )

    # Lead 2: leads.account_id is NULL, contacted via acc2 (@saburowe)
    l2 = conn.execute(
        """
        INSERT INTO leads (
            account_id, telegram_user_id, username, name, status, created_at, updated_at, provider
        ) VALUES (NULL, 820002, 'lead_two', 'Lead Two', 'waiting', ?, ?, 'telegram')
        """,
        (now, now),
    ).lastrowid
    d2 = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, created_at, updated_at
        ) VALUES (?, 'user', 820002, 'lead_two', 'Lead Two', 'telegram', 0, 0, ?, 'Привет от saburowe', 0, 0, ?, ?, ?)
        """,
        (acc2_id, now, l2, now, now),
    ).lastrowid
    conn.execute("UPDATE leads SET dialog_id = ? WHERE id = ?", (d2, l2))
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (?, 5002, 'out', 'Привет от saburowe', ?, ?, ?)
        """,
        (d2, now, now, now),
    )

    # Lead 3: WhatsApp account without telegram_username -> username fields must be None
    l3 = conn.execute(
        """
        INSERT INTO leads (
            account_id, phone, name, status, created_at, updated_at, provider
        ) VALUES (?, '+79991112233', 'Lead WA', 'waiting', ?, ?, 'whatsapp')
        """,
        (wa_id, now, now),
    ).lastrowid

    # Campaign with recipients on acc1, acc2, and contacted-but-unassigned fallback via dialog
    camp_id = conn.execute(
        """
        INSERT INTO campaigns (
            name, account_id, account_ids_json, status, daily_limit, created_at, updated_at
        ) VALUES ('Same-Name Check', ?, ?, 'running', 50, ?, ?)
        """,
        (acc1_id, json.dumps([acc1_id, acc2_id]), now, now),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, name,
            status, current_step, assigned_account_id, sent_account_id,
            last_sent_at, created_at, updated_at
        ) VALUES (?, ?, 820001, 'lead_one', 'Lead One', 'in_progress', 1, ?, ?, ?, ?, ?)
        """,
        (camp_id, l1, acc1_id, acc1_id, now, now, now),
    )
    # Recipient 2 has sent_account_id=NULL & assigned_account_id=NULL -> must fall back to dialog acc2
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, name,
            status, current_step, assigned_account_id, sent_account_id,
            last_sent_at, created_at, updated_at
        ) VALUES (?, ?, 820002, 'lead_two', 'Lead Two', 'in_progress', 1, NULL, NULL, ?, ?, ?)
        """,
        (camp_id, l2, now, now, now),
    )
    conn.commit()

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        # 1. Campaign API
        camp_data = client.get(f"/api/campaigns/{camp_id}").json()
        recs = {r["username"]: r for r in camp_data["recipients"]}
        assert recs["lead_one"]["assigned_account_name"] == "Roman Saburov"
        assert recs["lead_one"]["assigned_account_username"] == "saabath"
        assert recs["lead_one"]["sent_account_username"] == "saabath"

        assert recs["lead_two"]["assigned_account_name"] == "Roman Saburov"
        assert recs["lead_two"]["assigned_account_username"] == "saburowe"
        assert recs["lead_two"]["sent_account_username"] == "saburowe"

        # 2. Leads list + single lead card API
        leads_by_id = {l["id"]: l for l in client.get("/api/leads").json()}
        assert leads_by_id[l1]["account_name"] == "Roman Saburov"
        assert leads_by_id[l1]["account_username"] == "saabath"
        assert leads_by_id[l1]["sent_account_username"] == "saabath"

        assert leads_by_id[l2]["account_name"] == "Roman Saburov"
        assert leads_by_id[l2]["account_username"] == "saburowe"
        assert leads_by_id[l2]["sent_account_username"] == "saburowe"

        assert leads_by_id[l3]["account_name"] == "Roman Saburov WA"
        assert leads_by_id[l3]["account_username"] is None
        assert leads_by_id[l3]["sent_account_username"] is None

        card_l1 = client.get(f"/api/leads/{l1}").json()
        assert card_l1["account_username"] == "saabath"
        assert card_l1["sent_account_username"] == "saabath"

        # 3. Leads CSV export
        csv_resp = client.get("/api/leads/export.csv")
        assert csv_resp.status_code == 200
        rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        csv_by_id = {int(r["id"]): r for r in rows}
        assert csv_by_id[l1]["account_username"] == "saabath"
        assert csv_by_id[l1]["sent_account_username"] == "saabath"
        assert csv_by_id[l2]["account_username"] == "saburowe"
        assert csv_by_id[l2]["sent_account_username"] == "saburowe"
        assert csv_by_id[l3]["account_username"] == ""

        # 4. Messages endpoint attaches account_username + account_name
        msgs_d1 = client.get(f"/api/dialogs/{d1}/messages").json()
        assert len(msgs_d1) == 1
        assert msgs_d1[0]["account_id"] == acc1_id
        assert msgs_d1[0]["account_username"] == "saabath"
        assert msgs_d1[0]["account_name"] == "Roman Saburov"

        # 5. Inbox search by @username filters cleanly
        inbox_saabath = client.get("/api/inbox", params={"q": "@saabath"}).json()
        assert len(inbox_saabath) == 1
        assert inbox_saabath[0]["id"] == d1
        assert inbox_saabath[0]["account_username"] == "saabath"

        # 6. Full client profile cleans/includes account_username
        prof_resp = client.get(f"/api/leads/{l1}/profile")
        assert prof_resp.status_code == 200
        prof = prof_resp.json()
        assert prof["outreach"][0]["sent_account_username"] == "saabath"
        assert prof["recent_messages"][0]["account_username"] == "saabath"
        assert prof["recent_messages"][0]["account_name"] == "Roman Saburov"

        # 7. Server-side lead search by @username (GET /api/leads?q=@saabath)
        search_saabath = client.get("/api/leads", params={"q": "@saabath"}).json()
        assert [l["id"] for l in search_saabath] == [l1]

        # 8. Unified inbox & peer_dialogs include clean account_username
        unified = client.get("/api/inbox/unified", params={"crm_only": 0}).json()
        unified_by_lid = {d["lead_id"]: d for d in unified["dialogs"]}
        assert unified_by_lid[l1]["account_username"] == "saabath"
        assert unified_by_lid[l1]["peer_dialogs"][0]["account_username"] == "saabath"
        assert unified_by_lid[l2]["account_username"] == "saburowe"

        # 9. POST /api/dialogs/{id}/messages attaches account_id, account_username, account_name
        post_msg = client.post(
            f"/api/dialogs/{d1}/messages",
            json={"text": "Тестовый исходящий ответ"},
        )
        assert post_msg.status_code == 200
        posted = post_msg.json()
        assert posted["account_id"] == acc1_id
        assert posted["account_username"] == "saabath"
        assert posted["account_name"] == "Roman Saburov"

        # 10. Today focus waiting_reply includes normalized account_username
        conn.execute("UPDATE dialogs SET last_from_peer = 1 WHERE id = ?", (d1,))
        conn.commit()
        focus = client.get("/api/focus/today").json()
        waiting_d1 = next(w for w in focus["waiting_reply"] if w["dialog_id"] == d1)
        assert waiting_d1["account_username"] == "saabath"


def test_dirty_db_usernames_normalized_without_double_at(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    now = utc_now()
    a1 = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at,
            health, updated_at, daily_limit, sent_today, provider
        ) VALUES ('+998336999642', 'data/sessions/demo_dirty1.session', 'connected', 920001, '@saabath', 'Roman Saburov', ?, 'active', ?, 20, 0, 'telegram')
        """,
        (now, now),
    ).lastrowid
    a2 = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at,
            health, updated_at, daily_limit, sent_today, provider
        ) VALUES ('+79026275254', 'data/sessions/demo_dirty2.session', 'connected', 920002, 'https://t.me/saburowe', 'Roman Saburov', ?, 'active', ?, 20, 0, 'telegram')
        """,
        (now, now),
    ).lastrowid
    a3 = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at,
            health, updated_at, daily_limit, sent_today, provider
        ) VALUES ('+79990001199', 'data/sessions/demo_dirty3.session', 'connected', 920003, '   ', 'Blank Uname', ?, 'active', ?, 20, 0, 'telegram')
        """,
        (now, now),
    ).lastrowid

    lid = conn.execute(
        """
        INSERT INTO leads (
            account_id, telegram_user_id, username, name, status, created_at, updated_at, provider
        ) VALUES (?, 830001, 'dirty_peer', 'Dirty Peer', 'talking', ?, ?, 'telegram')
        """,
        (a1, now, now),
    ).lastrowid
    d1 = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, created_at, updated_at
        ) VALUES (?, 'user', 830001, 'dirty_peer', 'Dirty Peer', 'telegram', 0, 0, ?, 'msg1', 1, 0, ?, ?, ?)
        """,
        (a1, now, lid, now, now),
    ).lastrowid
    d2 = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, created_at, updated_at
        ) VALUES (?, 'user', 830001, 'dirty_peer', 'Dirty Peer', 'telegram', 0, 0, ?, 'msg2', 0, 0, ?, ?, ?)
        """,
        (a2, now, lid, now, now),
    ).lastrowid
    d3 = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, created_at, updated_at
        ) VALUES (?, 'user', 830003, 'blank_peer', 'Blank Peer', 'telegram', 0, 0, ?, 'msg3', 1, 0, ?, ?)
        """,
        (a3, now, now, now),
    ).lastrowid
    conn.execute("UPDATE leads SET dialog_id = ? WHERE id = ?", (d1, lid))
    conn.commit()

    app = create_app(conn=conn, gateway=None)
    with TestClient(app) as client:
        lead_card_data = client.get(f"/api/leads/{lid}").json()
        assert lead_card_data["account_username"] == "saabath"
        assert lead_card_data["sent_account_username"] == "saabath"

        prof = client.get(f"/api/dialogs/{d2}/profile").json()
        assert {d["account_username"] for d in prof["dialogs"]} == {"saabath", "saburowe"}

        inbox_rows = {d["id"]: d for d in client.get("/api/inbox").json()}
        assert inbox_rows[d1]["account_username"] == "saabath"
        assert inbox_rows[d2]["account_username"] == "saburowe"
        assert inbox_rows[d3]["account_username"] is None

        unified = client.get("/api/inbox/unified").json()
        peer_unames = {
            p["account_username"]
            for d in unified["dialogs"]
            if d.get("lead_id") == lid
            for p in (d.get("peer_dialogs") or [])
        }
        assert peer_unames == {"saabath", "saburowe"}


def test_run_campaign_batch_records_sender_username_in_event(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    now = utc_now()
    acc1_id, _, _ = _seed_same_name_accounts(conn)
    app = create_app(conn=conn, gateway=FakeGateway(code="11111"))

    with TestClient(app) as client:
        camp_resp = client.post(
            "/api/campaigns",
            json={
                "name": "Event Username Check",
                "account_id": acc1_id,
                "daily_limit": 20,
                "steps": [
                    {
                        "step_order": 1,
                        "delay_hours": 0,
                        "template_text": "Hey {name}, quick UGC sample for {company}.",
                    }
                ],
            },
        )
        assert camp_resp.status_code == 200
        camp_id = camp_resp.json()["id"]

        lead_resp = client.post(
            "/api/leads",
            json={
                "name": "Target Brand",
                "username": "target_brand_user",
                "company": "TargetCo",
            },
        )
        assert lead_resp.status_code == 200
        lead_id = lead_resp.json()["id"]

        imp = client.post(
            f"/api/campaigns/{camp_id}/csv",
            json={"csv_text": "username,name,company\n@target_brand_user,Target Brand,TargetCo\n"},
        )
        assert imp.status_code == 200
        assert imp.json()["imported"] == 1

        run_resp = client.post(f"/api/campaigns/{camp_id}/run", json={"dry_run": False, "max_send": 1})
        assert run_resp.status_code == 200
        assert run_resp.json()["sent"] == 1

        ev_row = conn.execute(
            "SELECT title, meta_json FROM lead_events WHERE lead_id = ? AND event_type = 'outreach_sent' ORDER BY id DESC LIMIT 1",
            (lead_id,),
        ).fetchone()
        assert ev_row is not None
        assert "Отправлен шаг 1/1 кампании «Event Username Check»" in ev_row["title"]
        assert "@saabath" in ev_row["title"]
        meta = json.loads(ev_row["meta_json"])
        assert meta["account_username"] == "saabath"
