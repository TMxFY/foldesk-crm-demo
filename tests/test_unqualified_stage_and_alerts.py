"""Regression harness: unqualified ('Неквал') stage, alert suppression, queues & analytics."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.message import Message
import json
import urllib.request

from fastapi.testclient import TestClient
import pytest

from app.ai_inbox import (
    apply_intent_side_effects,
    compute_dialog_sla,
    ensure_ai_inbox_columns,
    is_dialog_ghosting_rescue,
)
from app.analytics import get_analytics_summary
from app.db import (
    AIRTABLE_PIPELINE_STAGES,
    DEFAULT_PIPELINE_STAGES,
    connect,
    init_db,
    is_waiting_our_answer,
    normalize_status,
    status_to_airtable,
    utc_now,
)
from app.digest import (
    apply_digest_callback,
    forward_urgent_notification_to_bot,
    is_closed_lead_status,
    send_lead_reply_notification,
    send_sla_breach_alerts,
)
from app.events import get_today_focus
from app.funnel_analytics import _evaluate_recipient_outcome, _load_dialog_and_booking_indexes, get_outreach_funnel
from app.inbox import apply_incoming, get_inbox_counts, list_inbox, stop_outreach_on_reply
from app.leads import bulk_leads_action, create_lead, search_leads, search_leads_windowed, update_lead
from app.main import _summarize_lead_items, create_app
from app.mcp_server import call_mcp_tool_handler
from app.security import has_valid_bot_webhook_secret


class _FakeHttpResp:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")
        self.headers = Message()
        self.status = 200

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _install_mock_opener(monkeypatch, calls: list[dict]):
    def fake_urlopen(req, timeout=10):
        body = json.loads(req.data.decode("utf-8")) if getattr(req, "data", None) else {}
        calls.append({"url": req.full_url, "body": body})
        return _FakeHttpResp({"ok": True, "result": {"message_id": 9000 + len(calls)}})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def _seed_account(conn, *, account_id: int = 1, phone: str = "+79991112233", username: str = "mgr_acc") -> int:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO accounts (
            id, phone, telegram_user_id, telegram_username, telegram_name,
            session_path, status, health, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'Manager', 'data/sessions/mgr.session', 'connected', 'active', ?, ?)
        """,
        (account_id, phone, 90000 + account_id, username, now, now),
    )
    conn.commit()
    return account_id


def _seed_dialog(
    conn,
    *,
    account_id: int,
    peer_id: int,
    username: str,
    title: str = "Test Lead",
    lead_id: int | None = None,
    last_from_peer: int = 1,
    unread_count: int = 1,
    ai_intent: str | None = None,
    last_message_at: str | None = None,
    last_message_preview: str = "Интересно, сколько стоит?",
) -> int:
    now = last_message_at or utc_now()
    ensure_ai_inbox_columns(conn)
    cur = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, lead_id,
            unread_count, last_message_preview, last_message_at, last_from_peer,
            ai_intent, is_group, is_bot, created_at, updated_at
        ) VALUES (?, 'user', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
        """,
        (
            account_id,
            peer_id,
            username,
            title,
            lead_id,
            unread_count,
            last_message_preview,
            now,
            last_from_peer,
            ai_intent,
            now,
            now,
        ),
    )
    dlg_id = int(cur.lastrowid)
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (?, 101, ?, ?, ?, ?, ?)
        """,
        (dlg_id, "in" if last_from_peer else "out", last_message_preview, now, now, now),
    )
    conn.commit()
    return dlg_id


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "8685610974:colleague-secret-token")
    monkeypatch.setenv("BOT_CHAT_ID", "978069541")
    monkeypatch.delenv("DISABLE_BOT_ALERTS", raising=False)
    monkeypatch.delenv("BOT_INCLUDE_DRAFTS", raising=False)
    monkeypatch.delenv("BOT_INCLUDE_PREVIEW", raising=False)
    monkeypatch.delenv("CRMTG_VPS_RUNTIME", raising=False)
    c = connect(tmp_path / "unqualified_test.db")
    init_db(c)
    yield c
    c.close()


def test_unqualified_stage_catalog_and_api_and_mcp(conn):
    def_by_key = {k: (lbl, pos, color) for k, lbl, pos, color in DEFAULT_PIPELINE_STAGES}
    at_by_key = {k: (lbl, pos, color) for k, lbl, pos, color in AIRTABLE_PIPELINE_STAGES}
    assert "unqualified" in def_by_key
    assert def_by_key["unqualified"][0] == "Неквал"
    assert def_by_key["unqualified"][2].lower() == "#fb923c"
    assert "unqualified" in at_by_key
    assert at_by_key["unqualified"][0] == "Неквал"
    assert at_by_key["unqualified"][2].lower() == "#fb923c"

    app = create_app(conn=conn)
    client = TestClient(app)
    resp = client.get("/api/pipeline/stages")
    assert resp.status_code == 200
    stages = {s["key"]: s for s in resp.json()}
    assert "unqualified" in stages
    assert stages["unqualified"]["label"] == "Неквал"
    assert stages["unqualified"]["color"].lower() == "#fb923c"

    mcp_res = call_mcp_tool_handler(conn, "get_pipeline_stages", {"ensure_airtable_stages": True})
    mcp_keys = [s["key"] for s in mcp_res["stages"]]
    assert "unqualified" in mcp_keys


def test_unqualified_aliases_search_and_idempotent_migration(tmp_path):
    db_path = tmp_path / "migrate_dq.db"
    c = connect(db_path)
    init_db(c)
    now = utc_now()
    # Simulate legacy prod lead with raw status='Disqualified'
    cur = c.execute(
        """
        INSERT INTO leads (name, username, status, airtable_status, created_at, updated_at)
        VALUES ('Legacy DQ', 'legacy_dq', 'Disqualified', '', ?, ?)
        """,
        (now, now),
    )
    dq_id = int(cur.lastrowid)
    c.commit()

    # Re-running init_db must idempotently normalize legacy status -> 'unqualified'
    init_db(c)
    row = c.execute("SELECT status, airtable_status FROM leads WHERE id = ?", (dq_id,)).fetchone()
    assert row["status"] == "unqualified"
    assert row["airtable_status"] == "Disqualified"

    for alias in (
        "unqualified",
        "Disqualified",
        "disqualified",
        "Неквал",
        "неквал",
        "нецелевой",
        "not qualified",
    ):
        assert normalize_status(alias, c) == "unqualified", f"alias failed: {alias}"
    assert status_to_airtable("unqualified") == "Disqualified"

    found = search_leads(c, status="Disqualified")
    assert any(int(r["id"]) == dq_id for r in found)
    c.close()


def test_unqualified_suppresses_all_alerts_sla_and_ghosting(conn, monkeypatch):
    calls: list[dict] = []
    _install_mock_opener(monkeypatch, calls)
    acc_id = _seed_account(conn)

    assert is_closed_lead_status("unqualified") is True
    assert is_closed_lead_status("new", "Disqualified") is True

    lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=71001,
        username="spam_guy",
        name="Spam Guy",
        status="unqualified",
    )
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S")
    dlg_id = _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=71001,
        username="spam_guy",
        lead_id=lead["id"],
        last_from_peer=1,
        unread_count=1,
        ai_intent="hot_positive",
        last_message_at=old_ts,
    )

    assert send_lead_reply_notification(
        conn,
        lead_handle="@spam_guy",
        account_handle="@mgr_acc",
        preview="Куплю всё!",
        dialog_id=dlg_id,
        lead_id=lead["id"],
        account_id=acc_id,
        peer_id=71001,
        telegram_message_id=101,
    ) is False
    assert calls == []

    sla_res = send_sla_breach_alerts(conn, alert_min=15)
    assert sla_res["sent"] == 0
    assert calls == []

    urg_res = forward_urgent_notification_to_bot(
        conn,
        dialog_id=dlg_id,
        lead_id=lead["id"],
        title="Срочно",
        body="Тест",
        kind="urgent",
    )
    assert urg_res["ok"] is False
    assert str(urg_res.get("skipped") or "").startswith("unbacked:")
    assert calls == []

    assert compute_dialog_sla(
        ai_intent="hot_positive",
        last_from_peer=1,
        last_message_at=old_ts,
        lead_status="unqualified",
    ) == ("none", None)
    assert compute_dialog_sla(
        ai_intent="hot_positive",
        last_from_peer=1,
        last_message_at=old_ts,
        lead_status="new",
        lead_airtable_status="Disqualified",
    ) == ("none", None)

    ghost_ts = (datetime.now(timezone.utc) - timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%S")
    assert is_dialog_ghosting_rescue(
        ai_intent="hot_positive",
        had_hot_inbound=True,
        last_from_peer=0,
        last_message_at=ghost_ts,
        lead_status="unqualified",
    ) is False
    assert is_dialog_ghosting_rescue(
        ai_intent="hot_positive",
        had_hot_inbound=True,
        last_from_peer=0,
        last_message_at=ghost_ts,
        lead_status="new",
        lead_airtable_status="Disqualified",
    ) is False


def test_unqualified_and_closed_excluded_from_waiting_and_focus_today(conn):
    acc_id = _seed_account(conn)
    assert is_waiting_our_answer(1, "unqualified") is False
    assert is_waiting_our_answer(1, "new", "Disqualified") is False

    statuses = ["talking", "unqualified", "lost", "won", "on_hold"]
    created = {}
    for idx, st in enumerate(statuses, start=1):
        lead = create_lead(
            conn,
            account_id=acc_id,
            telegram_user_id=72000 + idx,
            username=f"lead_{st}",
            name=f"Lead {st}",
            status=st,
        )
        dlg_id = _seed_dialog(
            conn,
            account_id=acc_id,
            peer_id=72000 + idx,
            username=f"lead_{st}",
            title=f"Lead {st}",
            lead_id=lead["id"],
            last_from_peer=1,
            unread_count=1,
        )
        created[st] = (lead["id"], dlg_id)

    waiting_rows = list_inbox(conn, chip="waiting")
    waiting_usernames = {r.get("username") for r in waiting_rows}
    assert waiting_usernames == {"lead_talking"}
    assert get_inbox_counts(conn)["waiting"] == 1

    focus = get_today_focus(conn)
    focus_usernames = {r.get("username") for r in focus["waiting_reply"]}
    assert focus_usernames == {"lead_talking"}


def test_unqualified_protected_from_reopen_and_not_interested_overwrite(conn, monkeypatch):
    calls: list[dict] = []
    _install_mock_opener(monkeypatch, calls)
    acc_id = _seed_account(conn)

    lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=73001,
        username="junk_reopen",
        name="Junk Reopen",
        status="unqualified",
    )
    dlg_id = _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=73001,
        username="junk_reopen",
        lead_id=lead["id"],
        last_from_peer=0,
        unread_count=0,
    )

    msg_ts = (datetime.now(timezone.utc) + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
    apply_incoming(
        conn,
        acc_id,
        {
            "peer_type": "user",
            "telegram_user_id": 73001,
            "username": "junk_reopen",
            "name": "Junk Reopen",
            "telegram_message_id": 202,
            "text": "Привет, ещё раз пишу!",
            "sent_at": msg_ts,
            "direction": "in",
        },
    )
    after_in = conn.execute("SELECT status, airtable_status FROM leads WHERE id = ?", (lead["id"],)).fetchone()
    assert after_in["status"] == "unqualified"
    assert after_in["airtable_status"] == "Disqualified"
    assert calls == []

    apply_intent_side_effects(
        conn,
        dlg_id,
        {"intent": "not_interested", "confidence": 0.99, "is_hot": False, "ooo_return_date": None},
    )
    after_dnc = conn.execute("SELECT status, do_not_contact FROM leads WHERE id = ?", (lead["id"],)).fetchone()
    assert after_dnc["status"] == "unqualified"
    assert int(after_dnc["do_not_contact"] or 0) == 1


def test_update_lead_unqualified_stops_outreach_and_clears_snooze(conn):
    acc_id = _seed_account(conn)
    now = utc_now()
    lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=74001,
        username="stop_me_dq",
        name="Stop Me DQ",
        status="talking",
    )
    future_snooze = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    conn.execute("UPDATE leads SET snooze_until = ? WHERE id = ?", (future_snooze, lead["id"]))
    cur_c = conn.execute(
        "INSERT INTO campaigns (name, status, account_id, created_at, updated_at) VALUES ('Camp DQ', 'running', ?, ?, ?)",
        (acc_id, now, now),
    )
    camp_id = int(cur_c.lastrowid)
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, status, current_step, created_at, updated_at
        ) VALUES (?, ?, 74001, 'stop_me_dq', 'pending', 0, ?, ?)
        """,
        (camp_id, lead["id"], now, now),
    )
    conn.commit()

    updated = update_lead(conn, lead["id"], status="unqualified")
    assert updated["status"] == "unqualified"
    assert updated["airtable_status"] == "Disqualified"

    snooze_val = conn.execute("SELECT snooze_until FROM leads WHERE id = ?", (lead["id"],)).fetchone()["snooze_until"]
    assert snooze_val is None
    rec = conn.execute(
        "SELECT status, error_text FROM campaign_recipients WHERE campaign_id = ? AND lead_id = ?",
        (camp_id, lead["id"]),
    ).fetchone()
    assert rec["status"] == "failed"
    assert "unqualified" in str(rec["error_text"] or "")


def test_analytics_and_funnel_exclude_unqualified(conn):
    acc_id = _seed_account(conn)
    now = utc_now()
    create_lead(conn, account_id=acc_id, username="u_new", name="New", status="new", amount=1000)
    create_lead(conn, account_id=acc_id, username="u_won", name="Won", status="won", amount=5000)
    create_lead(conn, account_id=acc_id, username="u_lost", name="Lost", status="lost", amount=2000)
    dq_lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=75004,
        username="u_dq",
        name="DQ Lead",
        status="unqualified",
        amount=9999,
    )

    summary = get_analytics_summary(conn, period="30d")
    funnel = summary["funnel"]
    assert funnel["active_leads"] == 1
    assert funnel["pipeline_value"] == 1000
    assert funnel["unqualified_leads"] == 1
    assert funnel["unqualified_value"] == 9999
    # closed_win_rate_pct must be won / (won + lost) = 1 / 2 = 50.0%, NOT 1/3
    assert funnel["closed_win_rate_pct"] == 50.0

    win_res = search_leads_windowed(conn, per_stage=50)
    assert win_res["totals"]["active_leads_count"] == 1
    assert win_res["totals"]["pipeline_value"] == 1000
    assert win_res["totals"]["unqualified_leads_count"] == 1
    assert win_res["totals"]["unqualified_value"] == 9999

    # Funnel analytics must not treat unqualified lead as positive_or_call even with positive reply text
    cur_c = conn.execute(
        "INSERT INTO campaigns (name, status, account_id, created_at, updated_at) VALUES ('Camp FA', 'running', ?, ?, ?)",
        (acc_id, now, now),
    )
    camp_id = int(cur_c.lastrowid)
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, status, current_step, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, 75004, 'u_dq', 'replied', 1, ?, ?, ?)
        """,
        (camp_id, dq_lead["id"], now, now, now),
    )
    _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=75004,
        username="u_dq",
        lead_id=dq_lead["id"],
        last_from_peer=1,
        unread_count=1,
        last_message_preview="Yes, sounds great, interested!",
    )
    conn.commit()
    out_funnel = get_outreach_funnel(conn, campaign_id=camp_id)
    assert out_funnel["summary"]["positive_or_call_total"] == 0
    assert out_funnel["summary"]["stages"]["positive_or_call"] == 0
    for row in out_funnel.get("leads", []):
        if row.get("lead_id") == dq_lead["id"]:
            assert row["stage"] != "positive_or_call"


def test_bot_inline_unqualify_button_and_callback_stops_alerts(conn, monkeypatch):
    calls: list[dict] = []
    _install_mock_opener(monkeypatch, calls)
    acc_id = _seed_account(conn)

    lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=76001,
        username="btn_lead",
        name="Btn Lead",
        status="talking",
    )
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=25)).strftime("%Y-%m-%dT%H:%M:%S")
    dlg_id = _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=76001,
        username="btn_lead",
        lead_id=lead["id"],
        last_from_peer=1,
        unread_count=1,
        ai_intent="hot_positive",
        last_message_at=old_ts,
    )

    # Reply notification without drafts has 🚫 Неквал button in second row
    assert send_lead_reply_notification(
        conn,
        lead_handle="@btn_lead",
        account_handle="@mgr_acc",
        preview="Тест",
        dialog_id=dlg_id,
        lead_id=lead["id"],
        account_id=acc_id,
        peer_id=76001,
        telegram_message_id=101,
        include_drafts=False,
    ) is True
    kb_reply = calls[-1]["body"]["reply_markup"]["inline_keyboard"]
    assert {"text": "🚫 Неквал", "callback_data": f"unqualify_dlg:{dlg_id}"} in [b for row in kb_reply for b in row]

    # Reply notification WITH drafts keeps kb[1][0] as ✍️ Свой ответ and puts 🚫 Неквал in kb[1]
    dlg_draft_id = _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=76002,
        username="btn_draft_lead",
        lead_id=create_lead(
            conn, account_id=acc_id, telegram_user_id=76002, username="btn_draft_lead", name="Draft", status="talking"
        )["id"],
        last_from_peer=1,
        unread_count=1,
        ai_intent="hot_positive",
        last_message_at=old_ts,
    )
    assert send_lead_reply_notification(
        conn,
        lead_handle="@btn_draft_lead",
        account_handle="@mgr_acc",
        preview="Сколько стоит?",
        dialog_id=dlg_draft_id,
        account_id=acc_id,
        peer_id=76002,
        telegram_message_id=101,
        include_drafts=True,
    ) is True
    kb_draft = calls[-1]["body"]["reply_markup"]["inline_keyboard"]
    assert kb_draft[1][0] == {"text": "✍️ Свой ответ", "callback_data": f"reply_dlg:{dlg_draft_id}"}
    assert {"text": "🚫 Неквал", "callback_data": f"unqualify_dlg:{dlg_draft_id}"} in kb_draft[1]

    # SLA alert also contains 🚫 Неквал button
    sla_res = send_sla_breach_alerts(conn, alert_min=15)
    assert sla_res["sent"] >= 1
    sla_kb = [b for c in calls if "SLA " in str(c["body"].get("text") or "") for row in c["body"]["reply_markup"]["inline_keyboard"] for b in row]
    assert {"text": "🚫 Неквал", "callback_data": f"unqualify_dlg:{dlg_id}"} in sla_kb

    # Clicking unqualify_dlg on existing lead marks it unqualified and suppresses future alerts
    cb_res = apply_digest_callback(conn, f"unqualify_dlg:{dlg_id}")
    assert cb_res["ok"] is True
    assert cb_res["action"] == "unqualified"
    assert cb_res["status"] == "unqualified"
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (lead["id"],)).fetchone()["status"] == "unqualified"

    calls.clear()
    assert send_lead_reply_notification(
        conn,
        lead_handle="@btn_lead",
        account_handle="@mgr_acc",
        preview="Новое сообщение",
        dialog_id=dlg_id,
        lead_id=lead["id"],
        account_id=acc_id,
        peer_id=76001,
        telegram_message_id=102,
    ) is False
    assert calls == []

    # Clicking unqualify_dlg on a dialog WITHOUT lead creates a lead with status='unqualified' and links dialog
    orphan_dlg_id = _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=76099,
        username="orphan_junk",
        title="Orphan Junk",
        lead_id=None,
        last_from_peer=1,
        unread_count=1,
    )
    cb_orphan = apply_digest_callback(conn, f"unqualify_dlg:{orphan_dlg_id}")
    assert cb_orphan["ok"] is True
    assert cb_orphan["status"] == "unqualified"
    orphan_lid = cb_orphan["lead_id"]
    assert conn.execute("SELECT lead_id FROM dialogs WHERE id = ?", (orphan_dlg_id,)).fetchone()["lead_id"] == orphan_lid
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (orphan_lid,)).fetchone()["status"] == "unqualified"

    # Clicking unqualify_lead marks lead unqualified
    lead2 = create_lead(conn, account_id=acc_id, username="unqual_by_id", name="By Id", status="waiting")
    cb_lead = apply_digest_callback(conn, f"unqualify_lead:{lead2['id']}")
    assert cb_lead["ok"] is True
    assert cb_lead["status"] == "unqualified"
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (lead2["id"],)).fetchone()["status"] == "unqualified"


def test_unqualify_callback_authz_and_vps_fail_closed_secret(conn, monkeypatch):
    acc_id = _seed_account(conn)
    lead = create_lead(conn, account_id=acc_id, username="authz_target", name="Target", status="talking")

    # Wrong chat_id must be denied without mutating status
    denied = apply_digest_callback(conn, f"unqualify_lead:{lead['id']}", chat_id="111111", require_chat_auth=True)
    assert denied["ok"] is False
    assert denied["error"] == "unauthorized_chat"
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (lead["id"],)).fetchone()["status"] == "talking"

    # Missing chat_id with require_chat_auth=True must be denied
    denied_empty = apply_digest_callback(conn, f"unqualify_lead:{lead['id']}", chat_id=None, require_chat_auth=True)
    assert denied_empty["ok"] is False
    assert denied_empty["error"] == "unauthorized_chat"

    # Webhook endpoint enforces HTTP 403 on unauthorized chat_id
    app = create_app(conn=conn)
    with TestClient(app) as client:
        monkeypatch.delenv("BOT_WEBHOOK_SECRET", raising=False)
        monkeypatch.delenv("MCP_API_KEY", raising=False)
        monkeypatch.delenv("CRMTG_VPS_RUNTIME", raising=False)
        r403 = client.post(
            "/api/digest/webhook",
            json={
                "update_id": 5001,
                "callback_query": {
                    "id": "cb_bad",
                    "data": f"unqualify_lead:{lead['id']}",
                    "message": {"chat": {"id": 111111}},
                },
            },
        )
        assert r403.status_code == 403
        assert conn.execute("SELECT status FROM leads WHERE id = ?", (lead["id"],)).fetchone()["status"] == "talking"

    # VPS runtime with no configured webhook secret must fail closed
    class _DummyReq:
        headers: dict = {}

    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    monkeypatch.delenv("BOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    assert has_valid_bot_webhook_secret(_DummyReq()) is False


def test_unqualified_has_no_company_sibling_collateral_and_bulk_stops_target_only(conn):
    acc_id = _seed_account(conn)
    now = utc_now()
    target = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=77001,
        username="target_emp",
        name="Target Emp",
        url="https://acme-corp.io",
        status="talking",
    )
    sibling = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=77002,
        username="sibling_emp",
        name="Sibling Emp",
        url="https://acme-corp.io",
        status="new",
    )
    bulk_target = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=77003,
        username="bulk_emp",
        name="Bulk Emp",
        url="https://acme-corp.io",
        status="talking",
    )
    future_snooze = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    conn.execute("UPDATE leads SET snooze_until = ? WHERE id = ?", (future_snooze, bulk_target["id"]))
    cur_c = conn.execute(
        "INSERT INTO campaigns (name, status, account_id, created_at, updated_at) VALUES ('Camp Sib', 'running', ?, ?, ?)",
        (acc_id, now, now),
    )
    camp_id = int(cur_c.lastrowid)
    for lid, uid, uname in (
        (target["id"], 77001, "target_emp"),
        (sibling["id"], 77002, "sibling_emp"),
        (bulk_target["id"], 77003, "bulk_emp"),
    ):
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, telegram_user_id, username, website, status, current_step, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'https://acme-corp.io', 'pending', 0, ?, ?)
            """,
            (camp_id, lid, uid, uname, now, now),
        )
    conn.commit()

    update_lead(conn, target["id"], status="unqualified")
    sib_rec = conn.execute("SELECT status FROM campaign_recipients WHERE lead_id = ?", (sibling["id"],)).fetchone()
    tgt_rec = conn.execute("SELECT status FROM campaign_recipients WHERE lead_id = ?", (target["id"],)).fetchone()
    assert tgt_rec["status"] == "failed"
    assert sib_rec["status"] == "pending"

    bulk_leads_action(conn, [bulk_target["id"]], "set_status", status="unqualified")
    assert conn.execute("SELECT snooze_until FROM leads WHERE id = ?", (bulk_target["id"],)).fetchone()["snooze_until"] is None
    assert conn.execute("SELECT status FROM campaign_recipients WHERE lead_id = ?", (bulk_target["id"],)).fetchone()["status"] == "failed"
    assert conn.execute("SELECT status FROM campaign_recipients WHERE lead_id = ?", (sibling["id"],)).fetchone()["status"] == "pending"


def test_unqualify_dlg_skips_bots_closes_duplicates_and_is_idempotent(conn):
    acc_id = _seed_account(conn)
    bot_dlg = _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=78001,
        username="random_helper_bot",
        title="Random Bot",
        lead_id=None,
    )
    res_bot = apply_digest_callback(conn, f"unqualify_dlg:{bot_dlg}")
    assert res_bot["ok"] is True
    assert res_bot["action"] == "unqualified_skipped_ineligible"
    assert res_bot["lead_id"] is None
    assert conn.execute("SELECT COUNT(*) FROM leads WHERE username = 'random_helper_bot'").fetchone()[0] == 0

    dup1 = create_lead(conn, account_id=acc_id, telegram_user_id=78002, username="dup_junk", name="Dup 1", status="talking")
    dup2 = create_lead(conn, account_id=acc_id, telegram_user_id=None, username="dup_junk", name="Dup 2", status="new")
    dup_dlg = _seed_dialog(conn, account_id=acc_id, peer_id=78002, username="dup_junk", lead_id=dup1["id"])
    res_dup = apply_digest_callback(conn, f"unqualify_dlg:{dup_dlg}")
    assert res_dup["ok"] is True
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (dup1["id"],)).fetchone()["status"] == "unqualified"
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (dup2["id"],)).fetchone()["status"] == "unqualified"

    old_stamp = "2026-01-01T00:00:00"
    conn.execute("UPDATE leads SET updated_at = ? WHERE id IN (?, ?)", (old_stamp, dup1["id"], dup2["id"]))
    conn.commit()
    res_repeat = apply_digest_callback(conn, f"unqualify_dlg:{dup_dlg}")
    assert res_repeat["ok"] is True
    assert conn.execute("SELECT updated_at FROM leads WHERE id = ?", (dup1["id"],)).fetchone()["updated_at"] == old_stamp
    assert conn.execute("SELECT updated_at FROM leads WHERE id = ?", (dup2["id"],)).fetchone()["updated_at"] == old_stamp


def test_airtable_dq_protected_from_ooo_not_interested_and_inapp_notif(conn, monkeypatch):
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    acc_id = _seed_account(conn)
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO leads (account_id, telegram_user_id, username, name, status, airtable_status, created_at, updated_at)
        VALUES (?, 79001, 'at_dq', 'AT DQ', 'new', 'Disqualified', ?, ?)
        """,
        (acc_id, now, now),
    )
    at_lid = int(cur.lastrowid)
    conn.commit()
    dlg_id = _seed_dialog(conn, account_id=acc_id, peer_id=79001, username="at_dq", lead_id=at_lid, last_from_peer=0, unread_count=0)

    # later_ooo must not snooze Disqualified lead
    apply_intent_side_effects(
        conn,
        dlg_id,
        {"intent": "later_ooo", "confidence": 0.9, "is_hot": False, "ooo_return_date": "2027-01-15"},
    )
    assert conn.execute("SELECT snooze_until FROM leads WHERE id = ?", (at_lid,)).fetchone()["snooze_until"] is None

    # not_interested must not overwrite airtable_status='Disqualified' into status='lost'
    apply_intent_side_effects(
        conn,
        dlg_id,
        {"intent": "not_interested", "confidence": 0.99, "is_hot": False, "ooo_return_date": None},
    )
    row = conn.execute("SELECT status, airtable_status, do_not_contact FROM leads WHERE id = ?", (at_lid,)).fetchone()
    assert row["status"] != "lost"
    assert row["airtable_status"] == "Disqualified"
    assert int(row["do_not_contact"] or 0) == 1

    # apply_incoming must not create in-app notification for Disqualified lead
    msg_ts = (datetime.now(timezone.utc) + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S")
    apply_incoming(
        conn,
        acc_id,
        {
            "peer_type": "user",
            "telegram_user_id": 79001,
            "username": "at_dq",
            "name": "AT DQ",
            "telegram_message_id": 303,
            "text": "Ping",
            "sent_at": msg_ts,
            "direction": "in",
        },
    )
    notifs = conn.execute("SELECT COUNT(*) FROM notifications WHERE dialog_id = ?", (dlg_id,)).fetchone()[0]
    assert notifs == 0


def test_analytics_by_source_c_waiting_ids_and_ab_outcome_exclude_unqualified(conn):
    acc_id = _seed_account(conn)
    now = utc_now()
    create_lead(conn, account_id=acc_id, username="src_won", name="Src Won", status="won", amount=5000, lead_source="TG Ads")
    dq = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=79501,
        username="src_dq",
        name="Src DQ",
        status="unqualified",
        amount=9999,
        lead_source="TG Ads",
    )
    cur_c = conn.execute(
        "INSERT INTO campaigns (name, status, account_id, created_at, updated_at) VALUES ('Camp AB', 'running', ?, ?, ?)",
        (acc_id, now, now),
    )
    camp_id = int(cur_c.lastrowid)
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, status, current_step, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, 79501, 'src_dq', 'replied', 1, ?, ?, ?)
        """,
        (camp_id, dq["id"], now, now, now),
    )
    _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=79501,
        username="src_dq",
        lead_id=dq["id"],
        last_from_peer=1,
        unread_count=3,
        ai_intent="hot_positive",
        last_message_preview="Sounds awesome, tell me more!",
    )
    conn.commit()

    summary = get_analytics_summary(conn, period="30d")
    by_src = {s["source"]: s for s in summary["charts"]["channels_and_sources"]["by_source"]}
    assert by_src["TG Ads"]["count"] == 1
    assert by_src["TG Ads"]["amount"] == 5000
    assert by_src["TG Ads"]["win_rate_pct"] == 100.0
    camps = {c["id"]: c for c in summary.get("outreach", {}).get("campaigns", [])}
    assert camp_id in camps
    assert camps[camp_id]["waiting_our_answer"] == 0

    rd = conn.execute(
        """
        SELECT cr.*, l.status AS lead_status, l.airtable_status AS lead_airtable_status,
               d.ai_intent AS ai_intent, d.last_message_preview AS last_in
        FROM campaign_recipients cr
        JOIN leads l ON l.id = cr.lead_id
        JOIN dialogs d ON d.lead_id = l.id
        WHERE cr.lead_id = ?
        """,
        (dq["id"],),
    ).fetchone()
    indexes = _load_dialog_and_booking_indexes(conn)
    outcome = _evaluate_recipient_outcome(dict(rd), camp_account_id=acc_id, indexes=indexes)
    assert outcome["is_positive"] is False
    assert outcome["is_junk"] is True


def test_digest_callback_fail_closed_empty_bot_chat_and_authorized_200(conn, monkeypatch):
    acc_id = _seed_account(conn)
    lead = create_lead(conn, account_id=acc_id, username="fc_target", name="FC Target", status="talking")

    # Empty BOT_CHAT_ID and empty kv_settings must fail closed when require_chat_auth=True
    monkeypatch.delenv("BOT_CHAT_ID", raising=False)
    monkeypatch.delenv("BOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    monkeypatch.delenv("CRMTG_VPS_RUNTIME", raising=False)
    conn.execute("DELETE FROM kv_settings WHERE key IN ('bot_chat_id', 'colleague_bot_chat_id')")
    conn.commit()

    denied = apply_digest_callback(
        conn,
        f"unqualify_lead:{lead['id']}",
        chat_id="999999",
        require_chat_auth=True,
    )
    assert denied["ok"] is False
    assert denied["error"] == "unauthorized_chat"
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (lead["id"],)).fetchone()["status"] == "talking"

    # Authorized webhook request with matching BOT_CHAT_ID returns HTTP 200 and updates status
    calls: list[dict] = []
    _install_mock_opener(monkeypatch, calls)
    monkeypatch.setenv("BOT_CHAT_ID", "777888999")
    app = create_app(conn=conn)
    with TestClient(app) as client:
        r200 = client.post(
            "/api/digest/webhook",
            json={
                "update_id": 5002,
                "callback_query": {
                    "id": "cb_ok",
                    "data": f"unqualify_lead:{lead['id']}",
                    "message": {"chat": {"id": 777888999}},
                },
            },
        )
        assert r200.status_code == 200
        body = r200.json()
        assert body["ok"] is True
        assert body["action"] == "unqualified"
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (lead["id"],)).fetchone()["status"] == "unqualified"


def test_unqualify_protects_won_signed_and_marks_lead_notifications_read(conn):
    acc_id = _seed_account(conn)
    won_lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=79601,
        username="won_safe",
        name="Won Safe",
        status="won",
    )
    signed_lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=79602,
        username="signed_safe",
        name="Signed Safe",
        status="talking",
    )
    conn.execute("UPDATE leads SET airtable_status = 'Signed' WHERE id = ?", (signed_lead["id"],))
    won_dlg_id = _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=79601,
        username="won_safe",
        lead_id=won_lead["id"],
    )
    active_lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=79603,
        username="dq_notif",
        name="DQ Notif",
        status="talking",
    )
    now = utc_now()
    conn.execute(
        """
        INSERT INTO notifications (user_target, kind, title, lead_id, read_at, created_at)
        VALUES ('all', 'reply', 'Unread lead alert', ?, NULL, ?)
        """,
        (active_lead["id"], now),
    )
    conn.commit()

    res_won_lead = apply_digest_callback(conn, f"unqualify_lead:{won_lead['id']}")
    assert res_won_lead["ok"] is True
    assert res_won_lead["action"] == "unqualified_skipped_won"
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (won_lead["id"],)).fetchone()["status"] == "won"

    res_signed_lead = apply_digest_callback(conn, f"unqualify_lead:{signed_lead['id']}")
    assert res_signed_lead["ok"] is True
    assert res_signed_lead["action"] == "unqualified_skipped_won"
    assert (
        conn.execute("SELECT airtable_status FROM leads WHERE id = ?", (signed_lead["id"],)).fetchone()[
            "airtable_status"
        ]
        == "Signed"
    )

    res_won_dlg = apply_digest_callback(conn, f"unqualify_dlg:{won_dlg_id}")
    assert res_won_dlg["ok"] is True
    assert res_won_dlg["action"] == "unqualified_skipped_won"
    assert res_won_dlg["status"] == "won"
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (won_lead["id"],)).fetchone()["status"] == "won"

    res_active = apply_digest_callback(conn, f"unqualify_lead:{active_lead['id']}")
    assert res_active["ok"] is True
    assert res_active["action"] == "unqualified"
    unread_left = conn.execute(
        "SELECT COUNT(*) FROM notifications WHERE lead_id = ? AND read_at IS NULL",
        (active_lead["id"],),
    ).fetchone()[0]
    assert unread_left == 0


def test_funnel_analytics_airtable_disqualified_even_with_call_is_junk(conn):
    acc_id = _seed_account(conn)
    now = utc_now()
    ld = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=79701,
        username="at_dq_call",
        name="AT DQ Call",
        status="new",
    )
    conn.execute("UPDATE leads SET airtable_status = 'Disqualified' WHERE id = ?", (ld["id"],))
    cur_c = conn.execute(
        "INSERT INTO campaigns (name, status, account_id, created_at, updated_at) VALUES ('Camp ATDQ', 'running', ?, ?, ?)",
        (acc_id, now, now),
    )
    camp_id = int(cur_c.lastrowid)
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, status, current_step, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, 79701, 'at_dq_call', 'replied', 1, ?, ?, ?)
        """,
        (camp_id, ld["id"], now, now, now),
    )
    conn.execute(
        """
        INSERT INTO calendar_events (title, start_at, status, lead_id, created_at, updated_at)
        VALUES ('Booked call', ?, 'scheduled', ?, ?, ?)
        """,
        (now, ld["id"], now, now),
    )
    conn.commit()

    out_funnel = get_outreach_funnel(conn, campaign_id=camp_id)
    assert out_funnel["summary"]["positive_or_call_total"] == 0
    assert out_funnel["summary"]["stages"]["positive_or_call"] == 0

    rd = conn.execute(
        """
        SELECT cr.*, l.status AS lead_status, l.airtable_status AS lead_airtable_status
        FROM campaign_recipients cr
        JOIN leads l ON l.id = cr.lead_id
        WHERE cr.lead_id = ?
        """,
        (ld["id"],),
    ).fetchone()
    indexes = _load_dialog_and_booking_indexes(conn)
    outcome = _evaluate_recipient_outcome(dict(rd), camp_account_id=acc_id, indexes=indexes)
    assert outcome["is_positive"] is False
    assert outcome["is_negative"] is True
    assert outcome["is_junk"] is True


def test_duplicate_open_plus_unqualified_suppresses_colleague_and_inapp_alerts(conn, monkeypatch):
    acc_id = _seed_account(conn)
    calls: list[dict] = []
    _install_mock_opener(monkeypatch, calls)
    monkeypatch.setenv("BOT_TOKEN", "8685610974:colleague-secret-token")
    monkeypatch.setenv("BOT_CHAT_ID", "978069541")
    now = utc_now()

    open_lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=79801,
        username="dup_mix",
        name="Dup Open",
        status="new",
    )
    dq_lead = create_lead(
        conn,
        account_id=acc_id,
        telegram_user_id=None,
        username="dup_mix",
        name="Dup DQ",
        status="unqualified",
    )
    acc2_id = _seed_account(conn, account_id=2, phone="+79991112244", username="mgr_acc2")
    dlg_open = _seed_dialog(
        conn,
        account_id=acc_id,
        peer_id=79801,
        username="dup_mix",
        lead_id=open_lead["id"],
        last_from_peer=0,
        unread_count=0,
    )
    dlg_nolead = _seed_dialog(
        conn,
        account_id=acc2_id,
        peer_id=79801,
        username="dup_mix",
        lead_id=None,
        last_from_peer=0,
        unread_count=0,
    )
    cur_c = conn.execute(
        "INSERT INTO campaigns (name, status, account_id, created_at, updated_at) VALUES ('Camp Dup', 'running', ?, ?, ?)",
        (acc_id, now, now),
    )
    camp_id = int(cur_c.lastrowid)
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, status, current_step, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, 79801, 'dup_mix', 'in_progress', 1, ?, ?, ?)
        """,
        (camp_id, open_lead["id"], now, now, now),
    )
    conn.commit()
    assert dq_lead["id"] != open_lead["id"]

    stop_outreach_on_reply(
        conn,
        account_id=acc_id,
        peer_id=79801,
        username="dup_mix",
        lead_id=open_lead["id"],
        preview="Hey!",
        force_event=True,
        notify=True,
    )
    assert calls == []

    msg_ts = (datetime.now(timezone.utc) + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S")
    apply_incoming(
        conn,
        acc_id,
        {
            "peer_type": "user",
            "telegram_user_id": 79801,
            "username": "dup_mix",
            "name": "Dup Open",
            "text": "Still here",
            "telegram_message_id": 555,
            "sent_at": msg_ts,
            "direction": "in",
        },
    )
    apply_incoming(
        conn,
        acc2_id,
        {
            "peer_type": "user",
            "telegram_user_id": 79801,
            "username": "dup_mix",
            "name": "Dup NoLead",
            "text": "Second ping",
            "telegram_message_id": 556,
            "sent_at": msg_ts,
            "direction": "in",
        },
    )
    notif_cnt = conn.execute(
        "SELECT COUNT(*) FROM notifications WHERE dialog_id IN (?, ?)",
        (dlg_open, dlg_nolead),
    ).fetchone()[0]
    assert notif_cnt == 0


def test_chip_counts_summarize_and_by_channel_exclude_unqualified_and_airtable_dq(conn):
    acc_id = _seed_account(conn)
    now = utc_now()
    active_lead = create_lead(
        conn,
        account_id=acc_id,
        username="chip_active",
        name="Chip Active",
        status="call_scheduled",
        amount=6000,
    )
    conn.execute("UPDATE leads SET video_status = 'waiting_videos' WHERE id = ?", (active_lead["id"],))

    unq_lead = create_lead(
        conn,
        account_id=acc_id,
        username="chip_unq",
        name="Chip Unq",
        status="unqualified",
        amount=9000,
    )
    conn.execute(
        "UPDATE leads SET video_status = 'videos_silent_24h', airtable_status = 'Call scheduled', segment = 'whale' WHERE id = ?",
        (unq_lead["id"],),
    )

    at_dq = create_lead(
        conn,
        account_id=acc_id,
        username="chip_atdq",
        name="Chip AT DQ",
        status="new",
        amount=8000,
    )
    conn.execute(
        "UPDATE leads SET airtable_status = 'Disqualified', video_status = 'waiting_videos', segment = 'whale' WHERE id = ?",
        (at_dq["id"],),
    )
    conn.commit()

    win = search_leads_windowed(conn, per_stage=10)
    assert win["chip_counts"] == {
        "all": 3,
        "waiting_videos": 1,
        "videos_silent_24h": 0,
        "calls": 1,
        "whales": 1,
    }

    rows = [dict(r) for r in conn.execute("SELECT * FROM leads").fetchall()]
    summarized = _summarize_lead_items(rows, per_stage=10)
    assert summarized["chip_counts"] == {
        "all": 3,
        "waiting_videos": 1,
        "videos_silent_24h": 0,
        "calls": 1,
        "whales": 1,
    }

    summary = get_analytics_summary(conn, period="30d")
    by_ch = {c["provider"]: c for c in summary["charts"]["channels_and_sources"]["by_channel"]}
    assert by_ch["telegram"]["leads_count"] == 1


