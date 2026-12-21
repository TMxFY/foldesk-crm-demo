from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import as_dict, connect, init_db, utc_now  # noqa: E402
from app.outreach import (  # noqa: E402
    _check_recipient_global_stop_or_dnc,
    _ensure_global_channel_stops_table,
    create_campaign,
    run_campaign_batch,
)
from leadgen.vps_autonomous_replenish import (  # noqa: E402
    _filter_existing_crm_leads,
    _insert_direct_segment_lead,
)
from tests.fake_gateway import FakeGateway  # noqa: E402


def _seed_account(conn, *, phone: str, username: str, daily_limit: int = 20) -> int:
    now = utc_now()
    tg_uid = abs(hash((phone, username))) % 500_000 + 100_000
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id, telegram_username,
            telegram_name, created_at, health, updated_at, daily_limit,
            sent_today, sent_date, access_scope, provider
        ) VALUES (?, ?, 'connected', ?, ?, ?, ?, 'active', ?, ?, 0, ?, 'workspace', 'telegram')
        """,
        (phone, f"data/sessions/dnc_{username}.session", tg_uid, username, username, now, now, daily_limit, now[:10]),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_recipient(
    conn,
    campaign_id: int,
    *,
    username: str,
    company: str = "AcmeAI",
    website: str = "https://acme.ai",
    extra: dict | None = None,
) -> tuple[int, int]:
    now = utc_now()
    cur_l = conn.execute(
        """
        INSERT INTO leads (
            name, username, company, niche, note, url, status, provider,
            segment, language, created_at, updated_at
        ) VALUES (?, ?, ?, 'SaaS', 'note', ?, 'new', 'telegram', 'whale', 'en', ?, ?)
        """,
        (username, username, company, website, now, now),
    )
    lid = int(cur_l.lastrowid)
    cur_r = conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, username, name, company, website,
            category, their_angle, step1_text, extra_json,
            current_step, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'SaaS', 'angle', ?, ?, 0, 'pending', ?, ?)
        """,
        (
            campaign_id,
            lid,
            username,
            username,
            company,
            website,
            f"Hey, checked out {company}. At SoftUGC we layer 2M+ guaranteed Tier-1 organic views/mo. Worth testing?",
            json.dumps(extra) if extra else None,
            now,
            now,
        ),
    )
    conn.commit()
    return int(cur_r.lastrowid), lid


class _MockTGClient:
    def __init__(self, messages_by_target: dict[str, object]) -> None:
        self.messages_by_target = messages_by_target
        self.checked_targets: list[str] = []
        self.raw_checked_targets: list[str] = []

    async def get_messages(self, target_entity, limit: int = 1):
        raw_key = str(target_entity)
        key = raw_key.strip().lstrip("@").lower()
        self.raw_checked_targets.append(raw_key)
        self.checked_targets.append(key)
        val = self.messages_by_target.get(raw_key, self.messages_by_target.get(key, []))
        if isinstance(val, Exception):
            raise val
        return val


class _HistoryAwareGateway(FakeGateway):
    def __init__(self, client: _MockTGClient) -> None:
        super().__init__()
        self.client = client
        self.sent_messages: list[tuple] = []

    async def fetch_messages(self, session_path: str, peer_id, limit: int = 50) -> list:
        key = str(peer_id).strip().lstrip("@").lower()
        raw = self.client.messages_by_target.get(str(peer_id), self.client.messages_by_target.get(key))
        if isinstance(raw, list):
            return [
                {
                    "telegram_message_id": int(m.get("id") or idx + 1),
                    "direction": "out" if m.get("out", True) else "in",
                    "text": str(m.get("text") or ""),
                    "sent_at": str(m.get("date") or utc_now()),
                }
                for idx, m in enumerate(raw)
                if isinstance(m, dict)
            ]
        return await super().fetch_messages(session_path, peer_id, limit=limit)

    async def send_message(self, session_path, peer_target, text, reply_to=None, **kwargs):
        self.sent_messages.append((session_path, peer_target, text))
        return await super().send_message(session_path, peer_target, text, reply_to, **kwargs)


def test_dnc_and_warm_statuses_block_outreach_check(tmp_path: Path) -> None:
    conn = connect(tmp_path / "dnc_statuses.db")
    init_db(conn)
    _ensure_global_channel_stops_table(conn)
    lead_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    if "do_not_contact" not in lead_cols:
        conn.execute("ALTER TABLE leads ADD COLUMN do_not_contact INTEGER NOT NULL DEFAULT 0")
    try:
        now = utc_now()
        # 1. rec with do_not_contact=1
        stopped, reason = _check_recipient_global_stop_or_dnc(conn, {"do_not_contact": 1})
        assert stopped is True
        assert reason == "lead_do_not_contact"

        # 2. Lead statuses & Airtable statuses
        for st in ("talking", "on_hold", "disqualified", "won"):
            ok, r = _check_recipient_global_stop_or_dnc(conn, {"lead_status": st})
            assert ok is True
            assert r == f"lead_status:{st}"
        for at in ("Signed", "In conversation", "Call scheduled", "On hold"):
            ok, r = _check_recipient_global_stop_or_dnc(conn, {"airtable_status": at})
            assert ok is True
            assert r == f"airtable_status:{at.lower()}"

        # 3. DB lead with do_not_contact=1 (not present in rec dict)
        conn.execute(
            """
            INSERT INTO leads (username, name, company, company_domain, status, airtable_status, do_not_contact, created_at, updated_at)
            VALUES ('dnc_db_user', 'DNC User', 'DncCo', 'dncco.io', 'new', 'New', 1, ?, ?)
            """,
            (now, now),
        )
        conn.commit()
        ok, r = _check_recipient_global_stop_or_dnc(conn, {"username": "dnc_db_user"})
        assert ok is True
        assert r == "lead_do_not_contact"

        # 4. Second contact at a client company domain
        ok_dom, r_dom = _check_recipient_global_stop_or_dnc(
            conn, {"username": "new_colleague", "website": "https://www.dncco.io/about"}
        )
        assert ok_dom is True
        assert "dncco.io" in r_dom
    finally:
        conn.close()


def test_global_stops_and_dialogs_block_replenish_even_with_new_handle(tmp_path: Path) -> None:
    conn = connect(tmp_path / "replenish_stops.db")
    init_db(conn)
    _ensure_global_channel_stops_table(conn)
    try:
        now = utc_now()
        acc_id = _seed_account(conn, phone="+905341112200", username="rep_sender")
        camp = create_campaign(
            conn,
            name="Whales EN Replenish — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        conn.executemany(
            """
            INSERT INTO global_channel_stops (username, company_domain, source_channel, reason, created_at)
            VALUES (?, ?, 'telegram', 'dnc_already_contacted_or_client', ?)
            """,
            [
                ("vokote", "upscale.trade", now),
                ("almazinn", "arbitragescanner.io", now),
                ("impetus13", "sumex.io", now),
            ],
        )
        conn.execute(
            """
            INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, provider, phone, is_group, unread_count, last_message_at, created_at, updated_at)
            VALUES (?, 'user', 555777, 'already_in_dialog', 'Existing Chat', 'telegram', '+15551234567', 0, 0, ?, ?, ?)
            """,
            (acc_id, now, now, now),
        )
        conn.commit()

        candidates = [
            {"username": "@vokote", "company": "Upscale Trade", "project_url": "https://upscale.trade"},
            {"username": "@almazinn", "company": "Arbitrage Scanner", "project_url": "https://arbitragescanner.io"},
            {"username": "@impetus13", "company": "Sumex", "project_url": "https://sumex.io"},
            # Different personal TG handle, same client company domain!
            {"username": "@new_upscale_marketer", "company": "Upscale Trade", "project_url": "https://upscale.trade/pricing"},
            {"username": "@new_sumex_growth", "company": "Sumex", "project_url": "https://sumex.io"},
            # Exists only in dialogs table
            {"username": "@already_in_dialog", "company": "DialogCo", "project_url": "https://dialogco.io"},
            # Truly fresh lead
            {"username": "@fresh_founder_xyz", "company": "FreshXYZ", "project_url": "https://freshxyz.io"},
        ]
        kept, dropped = _filter_existing_crm_leads(conn, candidates)
        assert dropped == 6
        assert [c["username"] for c in kept] == ["@fresh_founder_xyz"]

        # _insert_direct_segment_lead also refuses enrolling a stopped domain contact
        _lid, enrolled = _insert_direct_segment_lead(
            conn,
            {
                "username": "another_arbitrage_rep",
                "name": "Rep",
                "company": "Arbitrage Scanner",
                "project_url": "https://arbitragescanner.io",
            },
            campaign=camp,
            segment="whale",
            language="en",
            enroll_in_campaign=True,
        )
        assert enrolled is False
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM campaign_recipients WHERE username = 'another_arbitrage_rep'"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()


def test_live_prior_tg_history_guard_blocks_step1_and_allows_empty_or_reengage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "prior_tg_guard.db")
    init_db(conn)
    _ensure_global_channel_stops_table(conn)
    lead_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    if "do_not_contact" not in lead_cols:
        conn.execute("ALTER TABLE leads ADD COLUMN do_not_contact INTEGER NOT NULL DEFAULT 0")
    try:
        acc_id = _seed_account(conn, phone="+905341112299", username="hist_sender")
        camp = create_campaign(
            conn,
            name="Whales EN PriorHist — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_prior, l_prior = _seed_recipient(
            conn, camp["id"], username="had_dm_before", company="PriorCo", website="https://priorco.io"
        )
        r_empty, _l_empty = _seed_recipient(
            conn, camp["id"], username="clean_new_founder", company="CleanCo", website="https://cleanco.io"
        )
        r_reengage, _l_reengage = _seed_recipient(
            conn,
            camp["id"],
            username="reengage_allowed",
            company="ReengageCo",
            website="https://reengageco.io",
            extra={"allow_reengage_unread": "1"},
        )
        r_timeout, _l_timeout = _seed_recipient(
            conn, camp["id"], username="timeout_founder", company="TimeoutCo", website="https://timeoutco.io"
        )

        mock_client = _MockTGClient(
            {
                "had_dm_before": [{"id": 101, "text": "Old chat message"}],
                "clean_new_founder": [],
                "reengage_allowed": [{"id": 202, "text": "Unread old pitch"}],
                "timeout_founder": TimeoutError("tg slow"),
            }
        )
        gw = _HistoryAwareGateway(mock_client)

        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=10))
        assert res["sent"] == 2
        sent_targets = {str(p).lstrip("@").lower() for _, p, _ in gw.sent_messages}
        assert sent_targets == {"clean_new_founder", "reengage_allowed"}
        assert "reengage_allowed" not in mock_client.checked_targets

        rec_prior = as_dict(
            conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_prior,)).fetchone()
        )
        assert rec_prior["status"] == "failed"
        assert rec_prior["error_text"] == "global_stop:telegram:prior_tg_history"

        lead_prior = as_dict(
            conn.execute("SELECT status, do_not_contact FROM leads WHERE id = ?", (l_prior,)).fetchone()
        )
        assert int(lead_prior["do_not_contact"]) == 1
        assert lead_prior["status"] == "new"

        gcs_row = conn.execute(
            "SELECT username, company_domain, reason FROM global_channel_stops WHERE lead_id = ?",
            (l_prior,),
        ).fetchone()
        assert gcs_row is not None
        assert gcs_row["username"] == "had_dm_before"
        assert gcs_row["company_domain"] == "priorco.io"
        assert gcs_row["reason"] == "prior_tg_history"

        rec_empty = as_dict(conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (r_empty,)).fetchone())
        assert rec_empty["status"] == "completed"
        rec_re = as_dict(conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (r_reengage,)).fetchone())
        assert rec_re["status"] == "completed"
        rec_to = as_dict(conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (r_timeout,)).fetchone())
        assert rec_to["status"] == "pending"
    finally:
        conn.close()


def test_prior_history_username_fallback_on_peer_user_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "prior_tg_fallback.db")
    init_db(conn)
    _ensure_global_channel_stops_table(conn)
    lead_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    if "do_not_contact" not in lead_cols:
        conn.execute("ALTER TABLE leads ADD COLUMN do_not_contact INTEGER NOT NULL DEFAULT 0")
    try:
        acc_id = _seed_account(conn, phone="+905341112301", username="fb_sender")
        camp = create_campaign(
            conn,
            name="Whales EN Fallback — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_clean, _l_clean = _seed_recipient(
            conn, camp["id"], username="fb_clean_founder", company="CleanFB", website="https://cleanfb.io"
        )
        r_hist, l_hist = _seed_recipient(
            conn, camp["id"], username="fb_hist_founder", company="HistFB", website="https://histfb.io"
        )
        conn.execute("UPDATE campaign_recipients SET telegram_user_id = 700111 WHERE id = ?", (r_clean,))
        conn.execute("UPDATE leads SET telegram_user_id = 700111 WHERE id = ?", (_l_clean,))
        conn.execute("UPDATE campaign_recipients SET telegram_user_id = 700222 WHERE id = ?", (r_hist,))
        conn.execute("UPDATE leads SET telegram_user_id = 700222 WHERE id = ?", (l_hist,))
        conn.commit()

        mock_client = _MockTGClient(
            {
                "700111": ValueError("Could not find the input entity for PeerUser(user_id=700111)"),
                "@fb_clean_founder": [],
                "700222": ValueError("Could not find the input entity for PeerUser(user_id=700222)"),
                "@fb_hist_founder": [{"id": 55, "text": "We talked last year", "out": True}],
            }
        )
        gw = _HistoryAwareGateway(mock_client)

        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=10))
        assert res["sent"] == 1
        sent_targets = {str(p) for _, p, _ in gw.sent_messages}
        assert sent_targets == {"700111"}
        assert "@fb_clean_founder" in mock_client.raw_checked_targets
        assert "@fb_hist_founder" in mock_client.raw_checked_targets

        rec_clean = as_dict(conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (r_clean,)).fetchone())
        assert rec_clean["status"] == "completed"
        rec_hist = as_dict(conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_hist,)).fetchone())
        assert rec_hist["status"] == "failed"
        assert rec_hist["error_text"] == "global_stop:telegram:prior_tg_history"
        assert conn.execute("SELECT COUNT(*) FROM global_channel_stops WHERE lead_id = ?", (l_hist,)).fetchone()[0] == 1
    finally:
        conn.close()


def test_followup_step2_allows_clean_cold_and_blocks_old_history_or_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "prior_tg_followup.db")
    init_db(conn)
    _ensure_global_channel_stops_table(conn)
    lead_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    if "do_not_contact" not in lead_cols:
        conn.execute("ALTER TABLE leads ADD COLUMN do_not_contact INTEGER NOT NULL DEFAULT 0")
    try:
        acc_id = _seed_account(conn, phone="+905341112302", username="fu_sender")
        camp = create_campaign(
            conn,
            name="Whales EN FollowUp — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
                {"step_order": 2, "delay_hours": 0, "template_text": "{step2_text}"},
            ],
        )
        now_dt = datetime.now(timezone.utc)
        step1_iso = (now_dt - timedelta(days=4)).replace(microsecond=0).isoformat().replace("+00:00", "")
        old_iso = (now_dt - timedelta(days=18)).replace(microsecond=0).isoformat().replace("+00:00", "")

        def _seed_step1_sent(username: str, peer_id: int, company: str, website: str) -> tuple[int, int]:
            rec_id, lid = _seed_recipient(conn, camp["id"], username=username, company=company, website=website)
            conn.execute(
                """
                UPDATE campaign_recipients
                SET current_step = 1, status = 'in_progress', assigned_account_id = ?, sent_account_id = ?,
                    telegram_user_id = ?, last_sent_at = ?, step2_text = ?
                WHERE id = ?
                """,
                (acc_id, acc_id, peer_id, step1_iso, f"Quick follow-up for {company} on SoftUGC.", rec_id),
            )
            conn.execute("UPDATE leads SET telegram_user_id = ?, status = 'waiting' WHERE id = ?", (peer_id, lid))
            cur_d = conn.execute(
                """
                INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, provider, is_group, unread_count, last_message_at, last_from_peer, lead_id, created_at, updated_at)
                VALUES (?, 'user', ?, ?, ?, 'telegram', 0, 0, ?, 0, ?, ?, ?)
                """,
                (acc_id, peer_id, username, username, step1_iso, lid, step1_iso, step1_iso),
            )
            conn.execute(
                """
                INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
                VALUES (?, 10, 'out', 'Step 1 pitch', ?, ?, ?)
                """,
                (int(cur_d.lastrowid), step1_iso, step1_iso, step1_iso),
            )
            conn.commit()
            return rec_id, lid

        r_ok, _l_ok = _seed_step1_sent("fu_clean_cold", 800111, "CleanFU", "https://cleanfu.io")
        r_old, l_old = _seed_step1_sent("fu_old_history", 800222, "OldFU", "https://oldfu.io")
        r_rep, l_rep = _seed_step1_sent("fu_replied_in_tg", 800333, "RepFU", "https://repfu.io")

        mock_client = _MockTGClient(
            {
                "800111": [{"id": 10, "out": True, "date": step1_iso, "text": "Step 1 pitch"}],
                "800222": [
                    {"id": 10, "out": True, "date": step1_iso, "text": "Step 1 pitch"},
                    {"id": 5, "out": True, "date": old_iso, "text": "Old conversation"},
                ],
                "800333": [
                    {"id": 11, "out": False, "date": now_dt.isoformat(), "text": "Sure, tell me more"},
                    {"id": 10, "out": True, "date": step1_iso, "text": "Step 1 pitch"},
                ],
            }
        )
        gw = _HistoryAwareGateway(mock_client)

        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=10))
        assert res["sent"] == 1
        assert [str(p) for _, p, _ in gw.sent_messages] == ["800111"]

        assert as_dict(conn.execute("SELECT status, current_step FROM campaign_recipients WHERE id = ?", (r_ok,)).fetchone()) == {
            "status": "completed",
            "current_step": 2,
        }
        rr_old = as_dict(
            conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_old,)).fetchone()
        )
        assert rr_old["status"] == "failed"
        assert rr_old["error_text"] == "global_stop:telegram:prior_tg_history"
        assert int(conn.execute("SELECT do_not_contact FROM leads WHERE id = ?", (l_old,)).fetchone()[0]) == 1
        assert conn.execute("SELECT COUNT(*) FROM global_channel_stops WHERE lead_id = ?", (l_old,)).fetchone()[0] == 1

        rr_rep = as_dict(
            conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_rep,)).fetchone()
        )
        assert rr_rep["status"] == "replied"
        assert l_rep > 0

        # Direct unit check that _tg_check_prior_chat_history itself blocks incoming reply (out=False)
        from app.outreach import _tg_check_prior_chat_history

        has_prior_reply, reply_reason = asyncio.run(
            _tg_check_prior_chat_history(
                mock_client,
                "800333",
                expected_outreach_steps=1,
                first_outreach_at_iso=step1_iso,
            )
        )
        assert has_prior_reply is True
        assert reply_reason == "prior_tg_history"
    finally:
        conn.close()
