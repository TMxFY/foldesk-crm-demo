import ast
import asyncio
import hashlib
import hmac
import json
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import as_dict, connect, init_db, utc_now  # noqa: E402
from app.main import create_app  # noqa: E402
from app.outreach import (  # noqa: E402
    MAX_TG_SEND_TIMEOUT_RETRIES,
    TG_NON_PRIVATE_BLOCKED_ERROR,
    TG_PAID_STARS_REROUTED_ERROR,
    TG_PHONE_DIRECT_BLOCKED_ERROR,
    TG_PREMIUM_REQUIRED_ERROR,
    assign_stratified_variant,
    create_campaign,
    heal_transient_failed_recipients,
    run_autopilot_tick,
    run_campaign_batch,
)
from app.telegram_gateway import FakeGateway, GatewayError  # noqa: E402


def _seed_account(
    conn,
    *,
    phone: str,
    username: str,
    session_path: str | None = None,
    health: str = "active",
    status: str = "connected",
    daily_limit: int = 20,
    access_scope: str = "workspace",
    is_premium: bool = False,
) -> int:
    now = utc_now()
    sess = session_path or f"data/sessions/wave_c_{username}.session"
    tg_uid = abs(hash((phone, username))) % 500_000 + 100_000
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id, telegram_username,
            telegram_name, created_at, health, updated_at, daily_limit,
            sent_today, sent_date, access_scope, provider
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'telegram')
        """,
        (
            phone,
            sess,
            status,
            tg_uid,
            username,
            username,
            now,
            health,
            now,
            daily_limit,
            now[:10],
            access_scope,
        ),
    )
    acc_id = int(cur.lastrowid)
    if is_premium:
        conn.execute(
            """
            INSERT INTO kv_settings (key, value, updated_at)
            VALUES (?, '1', ?)
            ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = excluded.updated_at
            """,
            (f"account_is_premium:{acc_id}", now),
        )
    conn.commit()
    return acc_id


def _seed_whale_recipient(
    conn,
    campaign_id: int,
    *,
    username: str | None = None,
    phone: str | None = None,
    name: str = "Founder",
    company: str = "GlowSkin AI",
    telegram_user_id: int | None = None,
    assigned_account_id: int | None = None,
    sent_account_id: int | None = None,
    current_step: int = 0,
    status: str = "pending",
    extra: dict | None = None,
    step1_text: str | None = None,
    email: str | None = None,
) -> tuple[int, int]:
    now = utc_now()
    note = f"Scaling consumer reels for {company}"
    if email:
        note = f"{note} | {email}"
    lead_cur = conn.execute(
        """
        INSERT INTO leads (
            name, username, phone, telegram_user_id, company, niche,
            note, url, status, provider, segment, language, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'D2C Skincare', ?, 'https://glowskin.io', 'new', 'telegram', 'whale', 'en', ?, ?)
        """,
        (name, username, phone, telegram_user_id, company, note, now, now),
    )
    lead_id = int(lead_cur.lastrowid)
    extra_payload = dict(extra or {})
    if email:
        extra_payload.setdefault("email", email)
    extra_json = json.dumps(extra_payload) if extra_payload else None
    step1 = step1_text or f"Hey {name}, quick SoftUGC demo reels idea for {company}?"
    rec_cur = conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, assigned_account_id, sent_account_id,
            telegram_user_id, username, name, phone, company, website,
            category, their_angle, step1_text, extra_json, current_step,
            status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'https://glowskin.io', 'D2C Skincare',
                  'Consumer UGC reels', ?, ?, ?, ?, ?, ?)
        """,
        (
            campaign_id,
            lead_id,
            assigned_account_id,
            sent_account_id,
            telegram_user_id,
            username,
            name,
            phone,
            company,
            step1,
            extra_json,
            current_step,
            status,
            now,
            now,
        ),
    )
    conn.commit()
    return int(rec_cur.lastrowid), lead_id


def test_timeout_retry_rescues_transient_timeouts_and_fails_after_max_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    assert MAX_TG_SEND_TIMEOUT_RETRIES == 3

    conn = connect(tmp_path / "timeout_retry.db")
    init_db(conn)
    try:
        acc_id = _seed_account(conn, phone="+905341112233", username="tr_sender")
        camp = create_campaign(
            conn,
            name="Whales EN — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
                {"step_order": 2, "delay_hours": 48, "template_text": "Quick follow up for {company}"},
            ],
        )
        r_tabby, _ = _seed_whale_recipient(conn, camp["id"], username="tabby_ceo", company="Tabby")
        r_food, _ = _seed_whale_recipient(conn, camp["id"], username="foodvisor_cmo", company="Foodvisor")
        r_dead, _ = _seed_whale_recipient(conn, camp["id"], username="always_timeout", company="CatchBack")

        attempts: dict[str, int] = {}

        class _FlakyTimeoutGw(FakeGateway):
            async def send_message(self, session_path, peer_id, text, reply_to=None, image_path=None):
                key = str(peer_id).lstrip("@").lower()
                attempts[key] = attempts.get(key, 0) + 1
                if key == "tabby_ceo" and attempts[key] <= 2:
                    raise GatewayError("Таймаут отправки в Telegram")
                if key == "foodvisor_cmo" and attempts[key] <= 3:
                    raise asyncio.TimeoutError("simulated asyncio timeout")
                if key == "always_timeout":
                    raise TimeoutError("Таймаут отправки в Telegram")
                return await super().send_message(session_path, peer_id, text, reply_to=reply_to, image_path=image_path)

        gw = _FlakyTimeoutGw(
            dialogs=[
                {"telegram_user_id": 601001, "username": "tabby_ceo", "name": "Tabby"},
                {"telegram_user_id": 601002, "username": "foodvisor_cmo", "name": "Foodvisor"},
                {"telegram_user_id": 601003, "username": "always_timeout", "name": "CatchBack"},
            ]
        )
        # Ensure we match username via peer_id map
        conn.execute("UPDATE campaign_recipients SET telegram_user_id = NULL WHERE campaign_id = ?", (camp["id"],))
        conn.commit()
        gw.dialogs = []  # keep synthetic peer_id so peer_target is @username

        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=10))
        assert res["sent"] == 2
        assert attempts["tabby_ceo"] == 3
        assert attempts["foodvisor_cmo"] == 4
        assert attempts["always_timeout"] == MAX_TG_SEND_TIMEOUT_RETRIES + 1

        row_tabby = as_dict(conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (r_tabby,)).fetchone())
        row_food = as_dict(conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (r_food,)).fetchone())
        row_dead = as_dict(conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (r_dead,)).fetchone())
        assert row_tabby["status"] == "in_progress" and row_tabby["current_step"] == 1
        assert row_food["status"] == "in_progress" and row_food["current_step"] == 1
        assert row_dead["status"] == "failed"
        assert "Таймаут" in (row_dead["error_text"] or "")

        # Transient timeout healer rescues Russian 'Таймаут' back to pending
        healed = heal_transient_failed_recipients(conn, camp["id"])
        assert healed == 1
        row_dead_after = as_dict(conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (r_dead,)).fetchone())
        assert row_dead_after["status"] == "pending"
    finally:
        conn.close()


def test_private_dm_only_guard_blocks_channels_groups_and_bots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "private_dm.db")
    init_db(conn)
    try:
        acc_id = _seed_account(conn, phone="+447700900111", username="uk_sender")
        camp = create_campaign(
            conn,
            name="Whales EN — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_bot, _ = _seed_whale_recipient(conn, camp["id"], username="funding_helper_bot", company="BotCo")
        r_comm, _ = _seed_whale_recipient(
            conn, camp["id"], username="PivexFundedOfficialCommunity", company="Pivex"
        )
        r_chan_meta, _ = _seed_whale_recipient(
            conn,
            camp["id"],
            username="fundingtraders_live",
            company="FundingTraders",
            extra={"peer_type": "channel", "is_channel": True},
        )
        r_live_chan, _ = _seed_whale_recipient(
            conn, camp["id"], username="looks_normal_chan", company="LiveChan"
        )
        r_human, _ = _seed_whale_recipient(conn, camp["id"], username="real_founder_jane", company="GlowCo")

        class _SearchChannelGw(FakeGateway):
            async def search_dialogs(self, session_path: str, query: str, limit: int = 10):
                q = query.lstrip("@").lower()
                if q == "looks_normal_chan":
                    return [
                        {
                            "telegram_user_id": -1001999888777,
                            "username": "looks_normal_chan",
                            "peer_type": "channel",
                            "is_channel": True,
                        }
                    ]
                if q == "real_founder_jane":
                    return [
                        {
                            "telegram_user_id": 771199,
                            "username": "real_founder_jane",
                            "peer_type": "user",
                        }
                    ]
                return []

        gw = _SearchChannelGw()
        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=10))
        assert res["sent"] == 1
        assert len(gw.sent) == 1
        assert gw.sent[0]["peer_id"] == 771199

        for blocked_rid in (r_comm, r_chan_meta, r_live_chan):
            row = as_dict(conn.execute("SELECT status, current_step, error_text FROM campaign_recipients WHERE id = ?", (blocked_rid,)).fetchone())
            assert row["status"] == "completed" and row["current_step"] == 0, (blocked_rid, row)
            assert TG_NON_PRIVATE_BLOCKED_ERROR in (row["error_text"] or ""), (blocked_rid, row)
        bot_row = as_dict(conn.execute("SELECT status, current_step, error_text FROM campaign_recipients WHERE id = ?", (r_bot,)).fetchone())
        assert bot_row["status"] == "completed" and bot_row["current_step"] == 0

        # Even on a QA campaign (where ICP filter is bypassed), Private-DM-Only guard STILL blocks *bot directly!
        camp_qa = create_campaign(
            conn,
            name="[QA] Private Gate Check",
            account_ids=[acc_id],
            daily_limit=10,
            status="running",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_qa_bot, _ = _seed_whale_recipient(conn, camp_qa["id"], username="qa_helper_bot", company="QaBotCo")
        res_qa = asyncio.run(run_campaign_batch(conn, camp_qa["id"], gateway=gw, max_send=5))
        assert res_qa["sent"] == 0
        qa_bot_row = as_dict(conn.execute("SELECT status, current_step, error_text FROM campaign_recipients WHERE id = ?", (r_qa_bot,)).fetchone())
        assert qa_bot_row["status"] == "completed" and qa_bot_row["current_step"] == 0
        assert TG_NON_PRIVATE_BLOCKED_ERROR in (qa_bot_row["error_text"] or "")

        human_row = as_dict(conn.execute("SELECT status, current_step FROM campaign_recipients WHERE id = ?", (r_human,)).fetchone())
        assert human_row["status"] == "completed" and human_row["current_step"] == 1
    finally:
        conn.close()


def test_preflight_contact_requirements_zero_stars_reroute_and_premium_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "stars_premium.db")
    init_db(conn)
    try:
        acc_std = _seed_account(conn, phone="+905340001111", username="std_sender", is_premium=False)
        acc_prem = _seed_account(conn, phone="+447700900222", username="prem_sender", is_premium=True)
        camp = create_campaign(
            conn,
            name="Whales EN — TG",
            account_ids=[acc_std, acc_prem],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_stars, lead_stars = _seed_whale_recipient(
            conn,
            camp["id"],
            username="paid_stars_whale",
            company="StarsBrand",
            assigned_account_id=acc_std,
            email="founder@starsbrand.io",
            phone="+971501112233",
        )
        r_prem, _ = _seed_whale_recipient(
            conn,
            camp["id"],
            username="premium_only_whale",
            company="PremBrand",
            assigned_account_id=acc_std,
        )
        r_free, _ = _seed_whale_recipient(
            conn,
            camp["id"],
            username="free_whale",
            company="FreeBrand",
            assigned_account_id=acc_std,
        )

        warmbly_calls: list[dict] = []
        fake_warmbly = types.ModuleType("app.warmbly_bridge")

        def _fake_enqueue(c, leads, *, campaign_id, dry_run=True, http_post_fn=None):
            warmbly_calls.append({"leads": leads, "campaign_id": campaign_id, "dry_run": dry_run})
            return {"ok": True, "queued": len(leads), "dry_run": dry_run}

        fake_warmbly.enqueue_leads_to_warmbly = _fake_enqueue
        monkeypatch.setitem(sys.modules, "app.warmbly_bridge", fake_warmbly)

        class _ReqGateway(FakeGateway):
            async def get_requirements_to_contact(self, session_path: str, usernames_or_peers: list[str]):
                out = {}
                for target in usernames_or_peers:
                    t = str(target).lstrip("@").lower()
                    if t.startswith("paid_stars_whale"):
                        out[target] = {"kind": "paid_stars", "stars_amount": 50}
                    elif t.startswith("premium_only_whale"):
                        out[target] = {"kind": "premium_only", "stars_amount": 0}
                    else:
                        out[target] = {"kind": "free", "stars_amount": 0}
                return out

        gw = _ReqGateway()
        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=10))
        assert res["sent"] == 2

        # 1. Paid Stars lead NEVER sent on Telegram -> rerouted to multichannel ($0 Stars!)
        stars_row = as_dict(conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (r_stars,)).fetchone())
        assert stars_row["status"] == "failed"
        assert stars_row["error_text"] == TG_PAID_STARS_REROUTED_ERROR
        assert not any("paid_stars_whale" in str(m.get("peer_id")) for m in gw.sent)
        assert len(warmbly_calls) == 1
        assert warmbly_calls[0]["dry_run"] is True
        assert warmbly_calls[0]["leads"][0]["email"] == "founder@starsbrand.io"
        ev = conn.execute(
            "SELECT * FROM lead_events WHERE lead_id = ? AND event_type = ?",
            (lead_stars, TG_PAID_STARS_REROUTED_ERROR),
        ).fetchone()
        assert ev is not None

        # 2. Premium-only lead routed off non-premium acc_std onto acc_prem!
        prem_row = as_dict(conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (r_prem,)).fetchone())
        assert prem_row["status"] == "completed"
        assert prem_row["sent_account_id"] == acc_prem

        # 3. Free lead sent on acc_std
        free_row = as_dict(conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (r_free,)).fetchone())
        assert free_row["status"] == "completed"
        assert free_row["sent_account_id"] == acc_std

        # 4. Premium-only when NO premium account is in pool -> fails with TG_PREMIUM_REQUIRED_ERROR
        camp_noprem = create_campaign(
            conn,
            name="Whales EN NoPrem — TG",
            account_ids=[acc_std],
            daily_limit=10,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_noprem, _ = _seed_whale_recipient(
            conn, camp_noprem["id"], username="premium_only_whale_noprem", company="NoPremCo"
        )
        res_np = asyncio.run(run_campaign_batch(conn, camp_noprem["id"], gateway=gw, max_send=5))
        assert res_np["sent"] == 0
        np_row = as_dict(conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_noprem,)).fetchone())
        assert np_row["status"] == "failed"
        assert np_row["error_text"] == TG_PREMIUM_REQUIRED_ERROR
    finally:
        conn.close()


def test_cis_geo_guard_excludes_plus7_on_whales_en_and_gcc_unless_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "cis_geo.db")
    init_db(conn)
    try:
        acc_cis = _seed_account(conn, phone="+79165550101", username="cis_ru_sim", daily_limit=20)
        acc_tr = _seed_account(conn, phone="+905345550102", username="tr_sim", daily_limit=20)

        camp_en = create_campaign(
            conn,
            name="Whales EN — TG",
            account_ids=[acc_cis, acc_tr],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        for i in range(3):
            _seed_whale_recipient(
                conn, camp_en["id"], username=f"whale_geo_{i}", company=f"GeoBrand{i}", assigned_account_id=acc_cis
            )

        gw = FakeGateway()
        res_en = asyncio.run(run_campaign_batch(conn, camp_en["id"], gateway=gw, max_send=10))
        assert res_en["sent"] == 3
        assert str(acc_cis) not in res_en["sent_by_account"]
        assert res_en["sent_by_account"] == {str(acc_tr): 3}

        # GCC campaign with ONLY +7 CIS account -> 0 sends until explicitly opted in
        camp_gcc = create_campaign(
            conn,
            name="GCC / MENA Whales — TG",
            account_ids=[acc_cis],
            daily_limit=10,
            status="running",
            segment="gcc_mena",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        _seed_whale_recipient(conn, camp_gcc["id"], username="dubai_founder", company="DubaiGlow")
        res_gcc_blocked = asyncio.run(run_campaign_batch(conn, camp_gcc["id"], gateway=gw, max_send=5))
        assert res_gcc_blocked["sent"] == 0

        # Explicit opt-in override allows +7 SIM
        conn.execute(
            "INSERT INTO kv_settings (key, value, updated_at) VALUES (?, '1', ?)",
            (f"campaign_allow_cis_sim:{camp_gcc['id']}", utc_now()),
        )
        conn.commit()
        res_gcc_optin = asyncio.run(run_campaign_batch(conn, camp_gcc["id"], gateway=gw, max_send=5))
        assert res_gcc_optin["sent"] == 1
        assert res_gcc_optin["sent_by_account"] == {str(acc_cis): 1}
    finally:
        conn.close()


def test_phone_direct_import_contacts_blocked_unless_phone_disposable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "phone_block.db")
    init_db(conn)
    try:
        acc_live = _seed_account(
            conn, phone="+905341000001", username="live_outreach", access_scope="workspace"
        )
        acc_disp = _seed_account(
            conn, phone="+905341000002", username="disp_checker", access_scope="phone_disposable"
        )

        # 1. Campaign with ONLY live workspace account MUST NOT call send_message_by_phone
        camp_live = create_campaign(
            conn,
            name="Whales EN LiveOnly — TG",
            account_ids=[acc_live],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_phone_only, _ = _seed_whale_recipient(
            conn, camp_live["id"], username=None, phone="+447700900333", company="PhoneOnlyCo"
        )
        r_stale_u, _ = _seed_whale_recipient(
            conn, camp_live["id"], username="missing_stale_u", phone="+447700900334", company="StaleCo"
        )

        class _SpyPhoneGw(FakeGateway):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.phone_calls: list[tuple[str, str]] = []

            async def send_message(self, session_path, peer_id, text, reply_to=None, image_path=None):
                if "missing_stale_u" in str(peer_id):
                    raise GatewayError("Could not find the input entity for PeerUser")
                return await super().send_message(session_path, peer_id, text, reply_to=reply_to, image_path=image_path)

            async def send_message_by_phone(self, session_path, phone, text, **kwargs):
                self.phone_calls.append((session_path, phone))
                return await super().send_message_by_phone(session_path, phone, text, **kwargs)

        gw = _SpyPhoneGw(
            phone_contacts={
                "+447700900333": {"telegram_user_id": 811333, "username": None},
                "+447700900334": {"telegram_user_id": 811334, "username": None},
                "+447700900335": {"telegram_user_id": 811335, "username": "found_disp_u"},
            }
        )
        res_live = asyncio.run(run_campaign_batch(conn, camp_live["id"], gateway=gw, max_send=10))
        assert res_live["sent"] == 0
        assert gw.phone_calls == []
        row_po = as_dict(conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_phone_only,)).fetchone())
        assert row_po["status"] == "failed"
        assert TG_PHONE_DIRECT_BLOCKED_ERROR in (row_po["error_text"] or "")
        row_st = as_dict(conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (r_stale_u,)).fetchone())
        assert row_st["status"] == "failed"

        # 2. Campaign with both workspace & phone_disposable routes phone-direct ONLY to phone_disposable!
        camp_mix = create_campaign(
            conn,
            name="Whales EN Disposable — TG",
            account_ids=[acc_live, acc_disp],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_disp, _ = _seed_whale_recipient(
            conn,
            camp_mix["id"],
            username=None,
            phone="+447700900335",
            company="DispTarget",
            assigned_account_id=acc_live,
        )
        res_mix = asyncio.run(run_campaign_batch(conn, camp_mix["id"], gateway=gw, max_send=5))
        assert res_mix["sent"] == 1
        assert len(gw.phone_calls) == 1
        assert "disp_checker" in gw.phone_calls[0][0]
        row_d = as_dict(conn.execute("SELECT sent_account_id FROM campaign_recipients WHERE id = ?", (r_disp,)).fetchone())
        assert row_d["sent_account_id"] == acc_disp
    finally:
        conn.close()


def test_dead_account_auto_failover_and_autopilot_unread_drop_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "failover_unread.db")
    init_db(conn)
    try:
        acc_dead = _seed_account(conn, phone="+905342000001", username="dying_acc", daily_limit=20)
        acc_ok = _seed_account(conn, phone="+905342000002", username="healthy_acc", daily_limit=20)
        camp = create_campaign(
            conn,
            name="Whales EN Failover — TG",
            account_ids=[acc_dead, acc_ok],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
                {"step_order": 2, "delay_hours": 48, "template_text": "Followup for {company}"},
            ],
        )
        r1, _ = _seed_whale_recipient(conn, camp["id"], username="failover_lead_1", company="Brand1", assigned_account_id=acc_dead)
        r2, _ = _seed_whale_recipient(conn, camp["id"], username="failover_lead_2", company="Brand2", assigned_account_id=acc_dead)
        r_fu, _ = _seed_whale_recipient(
            conn,
            camp["id"],
            username="followup_pinned",
            company="BrandFU",
            assigned_account_id=acc_dead,
            sent_account_id=acc_dead,
            current_step=1,
            status="in_progress",
        )

        class _AuthDeadGw(FakeGateway):
            async def send_message(self, session_path, peer_id, text, reply_to=None, image_path=None):
                if "dying_acc" in str(session_path):
                    raise GatewayError("AuthKeyUnregisteredError: session unauthorized")
                return await super().send_message(session_path, peer_id, text, reply_to=reply_to, image_path=image_path)

        gw = _AuthDeadGw()
        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=1))
        assert res["sent"] == 1

        # acc_dead flipped unauthorized -> pending r2 was automatically failed over to acc_ok, while step>=1 followup stayed untouched!
        acc_dead_row = conn.execute("SELECT health FROM accounts WHERE id = ?", (acc_dead,)).fetchone()
        assert acc_dead_row["health"] == "unauthorized"
        r1_row = as_dict(conn.execute("SELECT sent_account_id, status FROM campaign_recipients WHERE id = ?", (r1,)).fetchone())
        r2_row = as_dict(conn.execute("SELECT assigned_account_id, status, current_step FROM campaign_recipients WHERE id = ?", (r2,)).fetchone())
        rfu_row = as_dict(conn.execute("SELECT assigned_account_id, sent_account_id, current_step FROM campaign_recipients WHERE id = ?", (r_fu,)).fetchone())
        assert r1_row["sent_account_id"] == acc_ok and r1_row["status"] == "in_progress"
        assert r2_row["assigned_account_id"] == acc_ok and r2_row["status"] == "pending" and r2_row["current_step"] == 0
        assert rfu_row["assigned_account_id"] == acc_dead and rfu_row["sent_account_id"] == acc_dead

        # Autopilot tick invokes detect_and_cooldown_unread_drop when tg_outreach_guards is present
        unread_calls: list[int] = []
        fake_guards = types.ModuleType("app.tg_outreach_guards")
        fake_guards.detect_and_cooldown_unread_drop = lambda c, **kw: unread_calls.append(1) or [acc_ok]
        fake_guards.failover_dead_account_pending = lambda c, did, **kw: {"dead_account_id": did, "reassigned": 0}
        monkeypatch.setitem(sys.modules, "app.tg_outreach_guards", fake_guards)

        tick_res = asyncio.run(run_autopilot_tick(conn, gateway=gw, max_send_per_campaign=0, force=True, jitter_range=None))
        assert tick_res["ran"] is True
        assert tick_res["unread_drop_cooled_ids"] == [acc_ok]
        assert len(unread_calls) == 1
    finally:
        conn.close()


def test_stratified_round_robin_ab_splits_evenly_within_each_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "stratified_ab.db")
    init_db(conn)
    try:
        acc1 = _seed_account(conn, phone="+905343000001", username="ab_acc_1", daily_limit=20)
        acc2 = _seed_account(conn, phone="+447700900302", username="ab_acc_2", daily_limit=20)

        # 1. Direct unit check: independent A/B round-robin per (campaign_id, account_id)
        seq_a1 = [assign_stratified_variant(conn, 999, acc1) for _ in range(6)]
        seq_a2 = [assign_stratified_variant(conn, 999, acc2) for _ in range(4)]
        assert seq_a1 == ["A", "B", "A", "B", "A", "B"]
        assert seq_a2 == ["A", "B", "A", "B"]

        # 2. Live batch stratification across 2 accounts & 8 whale leads
        camp = create_campaign(
            conn,
            name="Whales EN AB Test — TG",
            account_ids=[acc1, acc2],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        for i in range(8):
            _seed_whale_recipient(conn, camp["id"], username=f"ab_lead_{i}", company=f"ABBrand{i}")

        gw = FakeGateway()
        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=8))
        assert res["sent"] == 8

        rows = conn.execute(
            "SELECT sent_account_id, variant_key FROM campaign_recipients WHERE campaign_id = ? ORDER BY id",
            (camp["id"],),
        ).fetchall()
        by_acc: dict[int, list[str]] = {}
        for r in rows:
            by_acc.setdefault(int(r["sent_account_id"]), []).append(str(r["variant_key"]))
        assert set(by_acc.keys()) == {acc1, acc2}
        for aid, vlist in by_acc.items():
            assert vlist.count("A") == 2, (aid, vlist)
            assert vlist.count("B") == 2, (aid, vlist)
    finally:
        conn.close()


def test_main_py_has_zero_bare_telegram_client_without_device_fingerprint_kwargs() -> None:
    main_path = ROOT / "app" / "main.py"
    src = main_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(main_path))
    required_kwargs = {
        "device_model",
        "system_version",
        "app_version",
        "lang_code",
        "system_lang_code",
    }
    tg_calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if name == "TelegramClient":
                tg_calls.append(node)
    assert tg_calls, "Expected TelegramClient(...) call in app/main.py"
    for call in tg_calls:
        kw_names = {kw.arg for kw in call.keywords if kw.arg is not None}
        missing = required_kwargs - kw_names
        assert not missing, f"Bare TelegramClient() at app/main.py:{call.lineno} missing {missing}"
    assert "deterministic_device_profile" in src


def test_wave_c_api_endpoints_fallback_delegation_snooze_and_webhook_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "api_wave_c.db")
    init_db(conn)
    gw = FakeGateway()
    app = create_app(conn=conn, gateway=gw)
    client = TestClient(app)

    try:
        acc_id = _seed_account(conn, phone="+905349990001", username="api_sender")
        now = utc_now()
        lead_id = int(
            conn.execute(
                """
                INSERT INTO leads (name, username, company, status, provider, created_at, updated_at)
                VALUES ('Alex Founder', 'alex_api_lead', 'ApiBrand', 'talking', 'telegram', ?, ?)
                """,
                (now, now),
            ).lastrowid
        )
        dialog_id = int(
            conn.execute(
                """
                INSERT INTO dialogs (
                    account_id, lead_id, peer_type, peer_id, username, title,
                    last_message_at, last_from_peer, unread_count, created_at, updated_at
                ) VALUES (?, ?, 'user', 555777, 'alex_api_lead', 'Alex Founder', ?, 1, 1, ?, ?)
                """,
                (acc_id, lead_id, now, now, now),
            ).lastrowid
        )
        conn.commit()

        # 1. Send & Snooze works natively (sends message + sets snooze_until + snooze_cancel_on_reply=1)
        r_snooze = client.post(
            f"/api/dialogs/{dialog_id}/send-snooze",
            json={"text": "Happy to send 3 quick SoftUGC demos — Thu or Fri?", "snooze_hours": 48},
        )
        assert r_snooze.status_code == 200, r_snooze.text
        s_data = r_snooze.json()
        assert s_data["ok"] is True
        assert s_data["snooze_hours"] == 48
        assert s_data["snooze_until"]
        assert s_data["snooze_cancel_on_reply"] == 1
        assert len(gw.sent) == 1
        l_row = as_dict(conn.execute("SELECT snooze_until, snooze_cancel_on_reply FROM leads WHERE id = ?", (lead_id,)).fetchone())
        assert l_row["snooze_until"] == s_data["snooze_until"]
        assert int(l_row["snooze_cancel_on_reply"]) == 1

        # 2. Clean 501 JSON fallback when optional sibling modules are absent
        for mod_name in ("app.tg_outreach_guards", "app.ai_inbox", "app.warmbly_bridge", "app.x_dm_worker", "leadgen.trojan_demo_queue"):
            monkeypatch.setitem(sys.modules, mod_name, None)

        assert client.get("/api/accounts/health-matrix").status_code == 501
        assert client.post(f"/api/accounts/{acc_id}/failover").status_code == 501
        assert client.post("/api/accounts/999999/failover").status_code == 404
        assert client.post(f"/api/dialogs/{dialog_id}/ai-draft", json={"mode": "the_go"}).status_code == 501
        assert client.post(f"/api/dialogs/{dialog_id}/ai-draft", json={"mode": "invalid_mode"}).status_code == 400
        assert client.get("/api/x-dm/queue").status_code == 501
        assert client.post("/api/x-dm/preview", json={"limit": 5}).status_code == 501
        assert client.get("/api/trojan/preview-queue").status_code == 501
        assert client.post("/api/trojan/1/decision", json={"decision": "approved"}).status_code == 501
        assert client.post("/api/trojan/1/decision", json={"decision": "bogus"}).status_code == 400

        # 3. Seamless delegation when sibling modules ARE present
        guards_mod = types.ModuleType("app.tg_outreach_guards")
        guards_mod.build_account_pool_health_matrix = lambda c, *, days=7: {
            "days": days,
            "accounts": [{"id": acc_id, "sim_geo": "TR", "read_rate_pct": 68.0}],
            "pool_median_read_rate_pct": 68.0,
        }
        guards_mod.failover_dead_account_pending = lambda c, aid, **kw: {
            "dead_account_id": aid,
            "reassigned": 3,
        }
        monkeypatch.setitem(sys.modules, "app.tg_outreach_guards", guards_mod)

        ai_mod = types.ModuleType("app.ai_inbox")
        ai_mod.generate_grounded_reply_draft = lambda c, did, *, mode="draft": {
            "draft": "Thu or Fri for a quick 15?",
            "mode": mode,
            "intent": "hot_positive",
            "used_llm": False,
            "warnings": [],
        }
        monkeypatch.setitem(sys.modules, "app.ai_inbox", ai_mod)

        warmbly_mod = types.ModuleType("app.warmbly_bridge")
        warmbly_mod.handle_warmbly_webhook = lambda c, payload: {
            "ok": True,
            "event": payload.get("event"),
            "global_stopped": True,
        }
        monkeypatch.setitem(sys.modules, "app.warmbly_bridge", warmbly_mod)

        xdm_mod = types.ModuleType("app.x_dm_worker")
        xdm_mod.load_x_dm_candidates = lambda c, sdir, *, limit=50: [
            {"x_handle": "founder_x", "company": "XBrand"}
        ]
        xdm_mod.build_x_dm_preview = lambda cands, *, limit=5: [
            {"x_handle": x["x_handle"], "message": f"Quick SoftUGC note for {x['company']}"}
            for x in cands[:limit]
        ]
        monkeypatch.setitem(sys.modules, "app.x_dm_worker", xdm_mod)

        trojan_mod = types.ModuleType("leadgen.trojan_demo_queue")
        trojan_mod.list_trojan_preview_queue = lambda c, *, status="pending", limit=50: [
            {"id": 7, "company": "TopWhale", "status": status}
        ]
        trojan_mod.decide_trojan_item = lambda c, item_id, decision, note="": {
            "ok": True,
            "id": item_id,
            "decision": decision,
            "note": note,
        }
        monkeypatch.setitem(sys.modules, "leadgen.trojan_demo_queue", trojan_mod)

        import app.funnel_analytics as funnel_mod

        monkeypatch.setattr(
            funnel_mod,
            "compute_stratified_ab_report",
            lambda c, campaign_id=None: {"campaign_id": campaign_id, "winner_status": "insufficient_sample"},
            raising=False,
        )
        monkeypatch.setattr(
            funnel_mod,
            "compute_rp100_and_source_weights",
            lambda c, *, days=30: {"days": days, "sources": [{"source": "meta_ads", "rp100_usd": 420.0}]},
            raising=False,
        )
        monkeypatch.setattr(
            funnel_mod,
            "record_calcom_booking",
            lambda c, payload: {"ok": True, "matched": True, "stage": "call_booked"},
            raising=False,
        )

        r_hm = client.get("/api/accounts/health-matrix?days=14")
        assert r_hm.status_code == 200 and r_hm.json()["days"] == 14

        r_fo = client.post(f"/api/accounts/{acc_id}/failover")
        assert r_fo.status_code == 200 and r_fo.json()["reassigned"] == 3

        r_ai = client.post(f"/api/dialogs/{dialog_id}/ai-draft", json={"mode": "the_go"})
        assert r_ai.status_code == 200
        assert r_ai.json()["mode"] == "the_go"
        assert len(gw.sent) == 1  # Human-in-the-loop: ai-draft MUST NEVER send!

        r_ab = client.get("/api/analytics/ab-rp100?days=30")
        assert r_ab.status_code == 200
        assert r_ab.json()["ab_report"]["winner_status"] == "insufficient_sample"
        assert r_ab.json()["source_weights"][0]["rp100_usd"] == 420.0

        r_xq = client.get("/api/x-dm/queue?limit=10")
        assert r_xq.status_code == 200 and r_xq.json()["count"] == 1
        r_xp = client.post("/api/x-dm/preview", json={"limit": 3})
        assert r_xp.status_code == 200 and r_xp.json()["dry_run"] is True and r_xp.json()["count"] == 1

        r_tq = client.get("/api/trojan/preview-queue?status=pending")
        assert r_tq.status_code == 200 and r_tq.json()["items"][0]["id"] == 7
        r_td = client.post("/api/trojan/7/decision", json={"decision": "approved", "note": "great hook"})
        assert r_td.status_code == 200 and r_td.json()["decision"] == "approved"

        # 4. Webhook secret authentication (including HMAC-SHA256 & CRM_REQUIRE_AUTH=1)
        monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
        monkeypatch.setenv("CALCOM_WEBHOOK_SECRET", "cal-sec-test-123")
        monkeypatch.setenv("WARMBLY_WEBHOOK_SECRET", "warmbly-sec-test-456")

        cal_payload = json.dumps({"triggerEvent": "BOOKING_CREATED", "payload": {"email": "a@b.io"}}).encode("utf-8")
        cal_sig = hmac.new(b"cal-sec-test-123", cal_payload, hashlib.sha256).hexdigest()

        assert client.post("/api/webhooks/calcom", content=cal_payload, headers={"content-type": "application/json"}).status_code == 401
        assert client.post(
            "/api/webhooks/calcom",
            content=cal_payload,
            headers={"content-type": "application/json", "x-cal-signature-256": "wrong"},
        ).status_code == 401
        r_cal_ok = client.post(
            "/api/webhooks/calcom",
            content=cal_payload,
            headers={"content-type": "application/json", "x-cal-signature-256": cal_sig},
        )
        assert r_cal_ok.status_code == 200 and r_cal_ok.json()["stage"] == "call_booked"

        wb_payload = {"event": "EMAIL_REPLY", "email": "founder@starsbrand.io"}
        assert client.post("/api/webhooks/warmbly", json=wb_payload).status_code == 401
        r_wb_ok = client.post(
            "/api/webhooks/warmbly",
            json=wb_payload,
            headers={"x-warmbly-webhook-secret": "warmbly-sec-test-456"},
        )
        assert r_wb_ok.status_code == 200 and r_wb_ok.json()["global_stopped"] is True
    finally:
        conn.close()
