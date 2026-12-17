from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import urllib.request

import pytest
from fastapi.testclient import TestClient

from app.ai_inbox import (
    call_copilot_relayfast,
    ensure_ai_inbox_columns,
    generate_dual_reply_drafts,
    generate_grounded_reply_draft,
    has_needy_language,
    load_softugc_qa_dataset,
)
from app.db import connect, init_db, utc_now
from app.digest import send_lead_reply_notification, send_sla_breach_alerts
from app.inbox import apply_incoming
from app.leads import create_lead
from app.main import create_app
from app.outreach import (
    _ensure_global_channel_stops_table,
    create_campaign,
    promote_due_secondary_contacts,
    run_campaign_batch,
)
from leadgen.softugc_v3_copy import validate_ru_formal_vy
from tests.fake_gateway import FakeGateway


class _FakeBotResp:
    def __init__(self, msg_id: int = 8001):
        self.status = 200
        self._body = json.dumps({"ok": True, "result": {"message_id": msg_id}}).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _install_bot_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    monkeypatch.setenv("BOT_TOKEN", "8685610974:step1TestBotToken")
    monkeypatch.setenv("BOT_CHAT_ID", "978069541")
    monkeypatch.delenv("DISABLE_BOT_ALERTS", raising=False)
    calls: list[dict] = []
    seq = {"n": 9000}

    def fake_urlopen(req, timeout=None, context=None):
        seq["n"] += 1
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        calls.append({"url": req.full_url, "body": body})
        return _FakeBotResp(msg_id=seq["n"])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return calls


def _seed_account(conn, *, phone: str = "+905301112233", username: str = "vlad_sdr") -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, telegram_user_id, telegram_username, telegram_name,
            session_path, status, health, daily_limit, sent_today, sent_date,
            created_at, updated_at
        ) VALUES (?, ?, ?, 'Vlad', ?, 'connected', 'active', 20, 0, ?, ?, ?)
        """,
        (
            phone,
            880001,
            username,
            f"data/sessions/{username}.session",
            now[:10],
            now,
            now,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_stop_outreach_on_reply_stops_company_domain_siblings_and_skips_generic_webmail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    _install_bot_spy(monkeypatch)
    conn = connect(tmp_path / "domain_stop.db")
    init_db(conn)
    _ensure_global_channel_stops_table(conn)
    try:
        acc_id = _seed_account(conn)
        camp = create_campaign(
            conn,
            name="Whales EN — SoftUGC v3",
            account_id=acc_id,
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="softugc_v3",
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
                {"step_order": 2, "delay_hours": 72, "template_text": "Bump for {company}"},
            ],
        )

        # Lead A (CMO at acme.io) & Lead B (CTO at acme.io)
        lead_a = create_lead(
            conn,
            name="Alice CMO",
            username="acme_cmo",
            telegram_user_id=71001,
            email="alice@acme.io",
            url="https://www.acme.io/about",
            company="Acme Inc",
            status="waiting",
            account_id=acc_id,
        )
        conn.execute(
            "UPDATE leads SET company_domain = 'acme.io', segment = 'whale', secondary_contact_json = ? WHERE id = ?",
            (json.dumps({"telegram_username": "acme_vp_growth", "name": "VP Growth", "fallback_after_days": 5}), lead_a["id"]),
        )
        lead_b = create_lead(
            conn,
            name="Bob CTO",
            username="acme_cto",
            telegram_user_id=71002,
            email="bob@acme.io",
            url="https://acme.io",
            company="Acme Inc",
            status="new",
            account_id=acc_id,
        )
        conn.execute(
            "UPDATE leads SET company_domain = 'acme.io', segment = 'whale' WHERE id = ?",
            (lead_b["id"],),
        )

        # Two unrelated Gmail leads must NEVER stop each other
        lead_g1 = create_lead(
            conn,
            name="Gmail One",
            username="gm_one",
            telegram_user_id=72001,
            email="one@gmail.com",
            status="waiting",
            account_id=acc_id,
        )
        lead_g2 = create_lead(
            conn,
            name="Gmail Two",
            username="gm_two",
            telegram_user_id=72002,
            email="two@gmail.com",
            status="new",
            account_id=acc_id,
        )

        now = utc_now()
        old_sent = "2026-12-01T10:00:00"
        rec_a = conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id, sent_account_id,
                telegram_user_id, username, name, company, website, step1_text,
                current_step, status, last_sent_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 71001, 'acme_cmo', 'Alice CMO', 'Acme Inc', 'https://acme.io',
                      'Hey Alice, open to testing SoftUGC views for Acme Inc?', 2, 'in_progress', ?, ?, ?)
            """,
            (camp["id"], lead_a["id"], acc_id, acc_id, old_sent, now, now),
        ).lastrowid
        rec_b = conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id,
                telegram_user_id, username, name, company, website, step1_text,
                current_step, status, created_at, updated_at
            ) VALUES (?, ?, ?, 71002, 'acme_cto', 'Bob CTO', 'Acme Inc', 'https://acme.io',
                      'Hey Bob, open to testing SoftUGC views for Acme Inc?', 0, 'pending', ?, ?)
            """,
            (camp["id"], lead_b["id"], acc_id, now, now),
        ).lastrowid
        rec_g1 = conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id, sent_account_id,
                telegram_user_id, username, name, company, step1_text,
                current_step, status, last_sent_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 72001, 'gm_one', 'Gmail One', 'Indie One',
                      'Hey, open to testing SoftUGC views?', 1, 'in_progress', ?, ?, ?)
            """,
            (camp["id"], lead_g1["id"], acc_id, acc_id, old_sent, now, now),
        ).lastrowid
        rec_g2 = conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id,
                telegram_user_id, username, name, company, step1_text,
                current_step, status, created_at, updated_at
            ) VALUES (?, ?, ?, 72002, 'gm_two', 'Gmail Two', 'Indie Two',
                      'Hey, open to testing SoftUGC views?', 0, 'pending', ?, ?)
            """,
            (camp["id"], lead_g2["id"], acc_id, now, now),
        ).lastrowid
        conn.commit()

        # 1. Reply from CMO (lead_a) stops lead_a AND sibling CTO (lead_b) across acme.io
        apply_incoming(
            conn,
            acc_id,
            {
                "telegram_user_id": 71001,
                "telegram_message_id": 101,
                "username": "acme_cmo",
                "name": "Alice CMO",
                "text": "Yes, send pricing and examples!",
                "sent_at": now,
                "direction": "in",
            },
        )

        st_a = conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (rec_a,)).fetchone()["status"]
        st_b = conn.execute(
            "SELECT status, error_text FROM campaign_recipients WHERE id = ?", (rec_b,)
        ).fetchone()
        assert st_a == "replied"
        assert st_b["status"] == "failed"
        assert "company_domain" in str(st_b["error_text"] or "")

        gcs_row = conn.execute(
            "SELECT company_domain, source_channel, reason FROM global_channel_stops WHERE lead_id = ?",
            (lead_a["id"],),
        ).fetchone()
        assert gcs_row is not None
        assert gcs_row["company_domain"] == "acme.io"
        assert gcs_row["source_channel"] == "telegram"
        assert gcs_row["reason"] == "tg_reply"

        # 2. Secondary DM promotion MUST skip acme.io
        assert promote_due_secondary_contacts(conn) == 0

        # 3. Reply from gm_one@gmail.com must NOT stop unrelated gm_two@gmail.com
        apply_incoming(
            conn,
            acc_id,
            {
                "telegram_user_id": 72001,
                "telegram_message_id": 201,
                "username": "gm_one",
                "name": "Gmail One",
                "text": "Tell me more",
                "sent_at": now,
                "direction": "in",
            },
        )
        assert conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (rec_g1,)).fetchone()["status"] == "replied"
        assert conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (rec_g2,)).fetchone()["status"] == "pending"

        # 4. Also verify send-time guard blocks any new pending recipient on acme.io
        rec_b2 = conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id,
                telegram_user_id, username, name, company, website, step1_text,
                current_step, status, created_at, updated_at
            ) VALUES (?, ?, ?, 71003, 'acme_other', 'Acme Other', 'Acme Inc', 'https://acme.io',
                      'Hey, open to testing SoftUGC views for Acme Inc?', 0, 'pending', ?, ?)
            """,
            (camp["id"], lead_b["id"], acc_id, now, now),
        ).lastrowid
        conn.commit()
        gw = FakeGateway()
        batch_res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=5))
        assert batch_res["sent"] == 1  # only gm_two is eligible; acme_other is blocked by global_channel_stops
        assert all(m["peer_id"] != "acme_other" and m["peer_id"] != 71003 for m in gw.sent)
        row_b2 = conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (rec_b2,)).fetchone()
        assert row_b2["status"] == "completed"
        assert "global_stop" in str(row_b2["error_text"] or "")
    finally:
        conn.close()


def test_softugc_qa_dataset_ssot_compliance() -> None:
    dataset = load_softugc_qa_dataset()
    assert len(dataset) >= 12
    raw_text = (Path(__file__).resolve().parents[1] / "app" / "softugc_qa_dataset.json").read_text(encoding="utf-8")
    low = raw_text.lower()
    for banned in ("creatoros", "revshare", "rev-share", "3 free", "50%+ us", "183.5m", "—", "--"):
        assert banned not in low, f"Forbidden token in softugc_qa_dataset.json: {banned}"

    seen_ids: set[str] = set()
    for entry in dataset:
        eid = str(entry.get("id") or "")
        assert eid and eid not in seen_ids
        seen_ids.add(eid)
        assert isinstance(entry.get("intent_tags"), list)
        assert isinstance(entry.get("trigger_keywords"), list) and len(entry["trigger_keywords"]) > 0
        assert isinstance(entry.get("links_to"), list)
        for lang in ("ru", "en"):
            block = entry.get(lang)
            assert isinstance(block, dict)
            for field in ("real_client_question", "winning_reply", "anti_example", "why_logic"):
                assert str(block.get(field) or "").strip(), f"Empty {eid}.{lang}.{field}"
        ok_vy, vy_reason = validate_ru_formal_vy(entry["ru"]["winning_reply"])
        assert ok_vy, f"{eid}.ru.winning_reply violated RU formal вы: {vy_reason}"


def test_ai_inbox_qa_grounding_and_dual_drafts(tmp_path: Path) -> None:
    conn = connect(tmp_path / "ai_qa.db")
    init_db(conn)
    ensure_ai_inbox_columns(conn)
    try:
        acc_id = _seed_account(conn)
        lead = create_lead(
            conn,
            name="Тимофей",
            username="mozg_tim",
            telegram_user_id=73001,
            company="MOZG AI",
            niche="AI SaaS",
            status="talking",
            account_id=acc_id,
        )
        conn.execute("UPDATE leads SET language = 'ru' WHERE id = ?", (lead["id"],))
        conn.commit()
        now = utc_now()
        dlg_id = conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title, provider,
                is_group, unread_count, last_message_at, last_message_preview,
                last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
            ) VALUES (?, 'user', 73001, 'mozg_tim', 'Тимофей', 'telegram', 0, 1, ?,
                      'Какая стоимость за 1000 просмотров и как отслеживать регистрации по UTM?', 1, 0, ?,
                      'pricing_question', ?, ?)
            """,
            (acc_id, now, lead["id"], now, now),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
            VALUES (?, 1, 'in', 'Какая стоимость за 1000 просмотров и как отслеживать регистрации по UTM?', ?, ?, ?)
            """,
            (dlg_id, now, now, now),
        )
        conn.commit()

        captured: list[str] = []

        def _fake_llm(prompt: str) -> str:
            captured.append(prompt)
            return "Ориентир $2-$3 CPM (тест 500K за $1,500), трекинг через ваши UTM. Давайте на 15 мин в чт или пт?"

        res_llm = generate_grounded_reply_draft(conn, int(dlg_id), mode="draft", llm_fn=_fake_llm)
        assert res_llm["used_llm"] is True
        assert "pricing_anchor" in res_llm["matched_qa_ids"]
        assert "tracking_and_cac" in res_llm["matched_qa_ids"]
        assert res_llm["why_short"]
        assert "WHY it works (causal logic):" in captured[0]
        assert "Next step link:" in captured[0]
        assert "AVOID (what lost real deals):" in captured[0]

        res_det = generate_grounded_reply_draft(conn, int(dlg_id), mode="draft")
        assert res_det["used_llm"] is False
        assert "UTM" in res_det["draft"]
        assert "SoftUGC" in res_det["draft"]
        assert "—" not in res_det["draft"]
        assert has_needy_language(res_det["draft"]) == []

        # Pure pricing query hits pricing_anchor ($1,500 / $2-$3 CPM) as #1
        conn.execute(
            "UPDATE messages SET text = 'Какая стоимость и какие расценки?' WHERE dialog_id = ?",
            (dlg_id,),
        )
        conn.commit()
        res_price = generate_grounded_reply_draft(conn, int(dlg_id), mode="draft")
        assert res_price["matched_qa_ids"][0] == "pricing_anchor"
        assert "$1,500" in res_price["draft"]
        assert "$2-$3 CPM" in res_price["draft"]

        dual = generate_dual_reply_drafts(conn, int(dlg_id), allow_llm=False)
        assert len(dual) == 2
        assert dual[0]["mode"] == "draft"
        assert dual[1]["mode"] == "the_go"
        assert dual[0]["draft"] != dual[1]["draft"]
    finally:
        conn.close()


def test_bot_alert_draft_only_storage_deeplink_webhook_secret_and_concurrent_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_bot_spy(monkeypatch)
    monkeypatch.setenv("CRMTG_AI_COPILOT_LLM", "0")
    conn = connect(tmp_path / "bot_drafts.db")
    init_db(conn)
    ensure_ai_inbox_columns(conn)
    gw = FakeGateway()
    try:
        acc_id = _seed_account(conn)
        lead = create_lead(
            conn,
            name="Sarah Founder",
            username="sarah_dtc",
            telegram_user_id=74001,
            company="LuminSkin",
            niche="DTC Skincare",
            status="talking",
            account_id=acc_id,
        )
        conn.execute("UPDATE leads SET language = 'en' WHERE id = ?", (lead["id"],))
        conn.commit()
        now = utc_now()
        dlg_id = int(
            conn.execute(
                """
                INSERT INTO dialogs (
                    account_id, peer_type, peer_id, username, title, provider,
                    is_group, unread_count, last_message_at, last_message_preview,
                    last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
                ) VALUES (?, 'user', 74001, 'sarah_dtc', 'Sarah Founder', 'telegram',
                          0, 1, ?, 'How much is pricing?', 1, 0, ?, 'pricing_question', ?, ?)
                """,
                (acc_id, now, lead["id"], now, now),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
            VALUES (?, 55, 'in', 'How much is pricing?', ?, ?, ?)
            """,
            (dlg_id, now, now, now),
        )
        conn.commit()

        ok = send_lead_reply_notification(
            conn,
            lead_handle="@sarah_dtc",
            account_handle="@vlad_sdr",
            preview="How much is pricing?",
            dialog_id=dlg_id,
            lead_id=lead["id"],
            account_id=acc_id,
            peer_id=74001,
            telegram_message_id=55,
            crm_url="https://crm.softugc.com",
            include_drafts=True,
        )
        assert ok is True
        assert len(calls) == 1
        body = calls[0]["body"]
        draft_rows = conn.execute(
            "SELECT * FROM bot_reply_drafts WHERE dialog_id = ? ORDER BY variant_index ASC",
            (dlg_id,),
        ).fetchall()
        assert len(draft_rows) == 2
        d1_id = int(draft_rows[0]["id"])
        d2_id = int(draft_rows[1]["id"])
        assert draft_rows[0]["used_at"] is None

        url_1 = f"https://crm.softugc.com/?dialog_id={dlg_id}&draft_id={d1_id}#inbox"
        url_2 = f"https://crm.softugc.com/?dialog_id={dlg_id}&draft_id={d2_id}#inbox"
        assert "💡 Вариант 1:" in body["text"]
        assert "💡 Вариант 2:" in body["text"]
        assert url_1 in body["text"]
        kb = body["reply_markup"]["inline_keyboard"]
        assert kb[0][0] == {"text": "💬 Черновик 1 в чат", "url": url_1}
        assert kb[0][1] == {"text": "💬 Черновик 2 в чат", "url": url_2}
        assert kb[1][0] == {"text": "✍️ Свой ответ", "callback_data": f"reply_dlg:{dlg_id}"}
        flat_json = json.dumps(kb, ensure_ascii=False)
        assert "send_draft:" not in flat_json
        assert "Отправить" not in flat_json

        # Verify SLA breach alerts also stay draft-only (zero send_draft buttons)
        monkeypatch.setenv("BOT_INCLUDE_DRAFTS", "1")
        calls.clear()
        sla_payloads: list[dict] = []
        send_sla_breach_alerts(
            conn,
            crm_url="https://crm.softugc.com",
            alert_min=5,
            now_utc=datetime.now(timezone.utc) + timedelta(minutes=20),
            send_fn=lambda p: (sla_payloads.append(p), True)[1],
        )
        assert len(sla_payloads) >= 1
        sla_kb = json.dumps(sla_payloads[0]["reply_markup"], ensure_ascii=False)
        assert "send_draft:" not in sla_kb
        assert "Отправить" not in sla_kb
        assert "💬 Черновик 1 в чат" in sla_kb
        assert "💬 Черновик 2 в чат" in sla_kb

        app = create_app(conn=conn, gateway=gw)
        with TestClient(app) as client:
            r_get = client.get(f"/api/bot-drafts/{d1_id}")
            assert r_get.status_code == 200
            assert r_get.json()["draft_text"] == draft_rows[0]["draft_text"]
            assert client.get("/api/bot-drafts/999999").status_code == 404

            r_list = client.get(f"/api/dialogs/{dlg_id}/bot-drafts")
            assert r_list.status_code == 200
            listed_ids = {int(x["id"]) for x in r_list.json()}
            assert d1_id in listed_ids and d2_id in listed_ids

            # Even a legacy cached send_draft callback NEVER sends anything to client
            calls.clear()
            r_disabled = client.post(
                "/api/digest/webhook",
                json={
                    "callback_query": {
                        "id": "cb_legacy_disabled",
                        "message": {"chat": {"id": 978069541}},
                        "data": f"send_draft:{d1_id}",
                    }
                },
            )
            assert r_disabled.status_code == 200
            j_dis = r_disabled.json()
            assert j_dis["ok"] is True
            assert j_dis["sent"] is False
            assert j_dis["disabled"] is True
            assert len(gw.sent) == 0
            assert any("answerCallbackQuery" in c["url"] for c in calls)

            # Enforce VPS runtime auth: X-Telegram-Bot-Api-Secret-Token gates /api/digest/webhook
            monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
            monkeypatch.setenv("MCP_API_KEY", "test_tg_secret_12345")
            cb_payload = {
                "callback_query": {
                    "id": "cb_auth_chk",
                    "message": {"chat": {"id": 978069541}},
                    "data": f"send_draft:{d1_id}",
                }
            }
            assert client.post("/api/digest/webhook", json=cb_payload).status_code == 401
            assert (
                client.post(
                    "/api/digest/webhook",
                    json=cb_payload,
                    headers={"X-Telegram-Bot-Api-Secret-Token": "wrong_secret"},
                ).status_code
                == 401
            )
            r_ok_secret = client.post(
                "/api/digest/webhook",
                json=cb_payload,
                headers={"X-Telegram-Bot-Api-Secret-Token": "test_tg_secret_12345"},
            )
            assert r_ok_secret.status_code == 200
            assert r_ok_secret.json()["disabled"] is True
            assert len(gw.sent) == 0

        # Verify generate_dual_reply_drafts runs both LLM calls concurrently
        barrier = threading.Barrier(2, timeout=3.0)
        seen_prompts: list[str] = []

        def _concurrent_llm(prompt_text: str) -> str:
            idx_num = len(seen_prompts) + 1
            seen_prompts.append(prompt_text)
            barrier.wait()
            return f"SoftUGC Tier-1 test 500K views at $1,500 (option {idx_num}: {'the_go' if '2 sentences' in prompt_text else 'direct'})."

        dual_conc = generate_dual_reply_drafts(conn, dlg_id, llm_fn=_concurrent_llm, timeout=18)
        assert len(dual_conc) == 2
        assert len(seen_prompts) == 2
        assert all(item["used_llm"] is True for item in dual_conc)
    finally:
        conn.close()


def test_webhook_non_reply_200_and_llm_polish_no_em_dash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import leadgen.relay_route as relay_route

    conn = connect(tmp_path / "webhook_polish.db")
    init_db(conn)
    ensure_ai_inbox_columns(conn)
    try:
        gw = FakeGateway()
        now = utc_now()
        acc_id = _seed_account(conn)
        lead = create_lead(
            conn,
            name="Иван",
            username="ru_lead_polish",
            telegram_user_id=9922001,
            company="TestBrand",
            niche="Beauty",
            status="talking",
            account_id=acc_id,
        )
        conn.execute("UPDATE leads SET language = 'ru' WHERE id = ?", (lead["id"],))
        dlg_id = int(
            conn.execute(
                """
                INSERT INTO dialogs (
                    account_id, peer_type, peer_id, username, title, provider,
                    is_group, unread_count, last_message_at, last_message_preview,
                    last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
                )
                VALUES (?, 'user', 9922001, 'ru_lead_polish', 'Иван', 'telegram',
                        0, 1, ?, 'Сколько стоит тест?', 1, 0, ?, 'pricing_question', ?, ?)
                """,
                (acc_id, now, lead["id"], now, now),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
            VALUES (?, 1, 'in', 'Сколько стоит тест?', ?, ?, ?)
            """,
            (dlg_id, now, now, now),
        )
        conn.commit()

        # 1. Webhook must return HTTP 200 on /start, plain non-reply messages, and edited_message
        app = create_app(conn=conn, gateway=gw)
        with TestClient(app) as client:
            r_start = client.post(
                "/api/digest/webhook",
                json={
                    "update_id": 1001,
                    "message": {
                        "message_id": 11,
                        "chat": {"id": 999888777, "type": "private"},
                        "from": {"id": 999888777, "username": "tim_tester"},
                        "text": "/start",
                    },
                },
            )
            assert r_start.status_code == 200
            j_start = r_start.json()
            assert j_start["ok"] is True
            assert j_start["replied"] is False
            assert j_start["ignored"] is True

            r_plain = client.post(
                "/api/bot/webhook",
                json={
                    "update_id": 1002,
                    "message": {
                        "message_id": 12,
                        "chat": {"id": 978069541, "type": "private"},
                        "text": "просто проверка",
                    },
                },
            )
            assert r_plain.status_code == 200
            assert r_plain.json()["ignored"] is True

            r_edit = client.post(
                "/api/digest/webhook",
                json={
                    "update_id": 1003,
                    "edited_message": {
                        "message_id": 12,
                        "chat": {"id": 978069541, "type": "private"},
                        "text": "отредактировано",
                    },
                },
            )
            assert r_edit.status_code == 200
            j_edit = r_edit.json()
            assert j_edit["ok"] is True
            assert j_edit["replied"] is False
            assert j_edit["ignored"] is True
            assert j_edit["reason"] == "edited_message"

            # Malformed update without message/edited_message/callback_query stays 400
            assert client.post("/api/digest/webhook", json={"update_id": 1004}).status_code == 400

        # 2. Russian draft sanitizer must scrub em-dash and punctuate before closer
        res_ru = generate_grounded_reply_draft(
            conn,
            int(dlg_id),
            mode="the_go",
            llm_fn=lambda _p: "Стоимость теста на 500K просмотров — $1,500",
        )
        assert "—" not in res_ru["draft"]
        assert "$1,500. Четверг или пятница на 15 минут, что удобнее?" in res_ru["draft"]

        # 3. RelayFast helper must use max_tokens=600 while preserving default timeout<=8
        captured: list[dict] = []
        monkeypatch.setattr(relay_route, "has_llm_api_key", lambda: True)
        monkeypatch.setattr(
            relay_route,
            "chat_with_model",
            lambda _msgs, **kw: (captured.append(dict(kw)), ("Тестовый ответ", "claude-sonnet-5"))[1],
        )
        res_call = call_copilot_relayfast("test prompt")
        assert res_call["draft"] == "Тестовый ответ"
        assert res_call["model"] == "claude-sonnet-5"
        assert len(captured) == 1
        assert captured[0]["max_tokens"] == 1600
        assert captured[0]["timeout"] <= 8
    finally:
        conn.close()
