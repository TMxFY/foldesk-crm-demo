"""Tests for Telegram & WhatsApp pre-send recipient safety & activity gates."""
from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest
import requests

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from app.db import as_dict, connect, init_db, utc_now  # noqa: E402
from app.outreach import (  # noqa: E402
    TG_RECIPIENT_SAFETY_SKIP_PREFIX,
    WA_RECIPIENT_UNREGISTERED_SKIP_PREFIX,
    create_campaign,
    run_campaign_batch,
)
from app.telegram_gateway import (  # noqa: E402
    FakeGateway,
    InMemoryTelegramGateway,
    TelethonGateway,
    classify_tg_user_safety,
)
from app.whatsapp_gateway import (  # noqa: E402
    DEFAULT_WA_DAILY_LIMIT,
    WhatsAppGateway,
    WhatsAppProtocol463Error,
)
from leadgen import waha_client  # noqa: E402
from real_session_helpers import (  # noqa: E402
    make_protocol_wa_client_factory,
    make_real_whatsmeow_db,
)


def _seed_tg_account(conn, *, phone: str, username: str) -> int:
    now = utc_now()
    tg_uid = abs(hash((phone, username))) % 500_000 + 200_000
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id, telegram_username,
            telegram_name, created_at, health, updated_at, daily_limit,
            sent_today, sent_date, access_scope, provider
        ) VALUES (?, ?, 'connected', ?, ?, ?, ?, 'active', ?, 20, 0, ?, 'workspace', 'telegram')
        """,
        (
            phone,
            f"data/sessions/safety_{username}.session",
            tg_uid,
            username,
            username,
            now,
            now,
            now[:10],
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_recipient(
    conn,
    campaign_id: int,
    *,
    username: str | None = None,
    phone: str | None = None,
    name: str = "Elena",
    company: str = "GlowBrand",
    telegram_user_id: int | None = None,
    provider: str = "telegram",
    assigned_account_id: int | None = None,
    sent_account_id: int | None = None,
    current_step: int = 0,
    status: str = "pending",
    last_sent_at: str | None = None,
) -> int:
    now = utc_now()
    lead_cur = conn.execute(
        """
        INSERT INTO leads (
            name, username, phone, telegram_user_id, company, niche,
            note, url, status, provider, segment, language, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'D2C Skincare', 'Scaling organic UGC reels', 'https://glowbrand.io',
                  'new', ?, 'whale', 'en', ?, ?)
        """,
        (name, username, phone, telegram_user_id, company, provider, now, now),
    )
    lead_id = int(lead_cur.lastrowid)
    step1 = f"Hey {name}, quick SoftUGC short-video reels idea for {company}?"
    rec_cur = conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, assigned_account_id, sent_account_id,
            telegram_user_id, username, name, phone, company, website,
            category, their_angle, step1_text, current_step, status,
            last_sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'https://glowbrand.io',
                  'D2C Skincare', 'Organic UGC reels', ?, ?, ?, ?, ?, ?)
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
            current_step,
            status,
            last_sent_at,
            now,
            now,
        ),
    )
    conn.commit()
    return int(rec_cur.lastrowid)


# ---------------------------------------------------------------------------
# 1. Telegram classify_tg_user_safety + TelethonGateway / InMemoryTelegramGateway
# ---------------------------------------------------------------------------


def test_classify_tg_user_safety_statuses_hard_skips_and_priority_boosts() -> None:
    from telethon.tl import types

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    res_online = classify_tg_user_safety(
        types.User(id=1, status=types.UserStatusOnline(expires=now + timedelta(minutes=5))),
        now_utc=now,
    )
    assert res_online["safe"] is True
    assert res_online["bucket"] == "online"
    assert res_online["priority"] == 100
    assert res_online["skip_reason"] == ""

    # CRITICAL: hidden last seen (UserStatusRecently = active within 1s-3d) MUST pass!
    res_recent = classify_tg_user_safety(
        types.User(id=2, status=types.UserStatusRecently()),
        now_utc=now,
    )
    assert res_recent["safe"] is True
    assert res_recent["bucket"] == "recently"
    assert res_recent["priority"] == 85

    res_week = classify_tg_user_safety(
        types.User(id=3, status=types.UserStatusLastWeek()),
        now_utc=now,
    )
    assert res_week["safe"] is True
    assert res_week["bucket"] == "last_week"
    assert res_week["priority"] == 65

    res_off_10d = classify_tg_user_safety(
        types.User(id=4, status=types.UserStatusOffline(was_online=now - timedelta(days=10))),
        max_inactive_days=30,
        now_utc=now,
    )
    assert res_off_10d["safe"] is True
    assert res_off_10d["bucket"] == "offline_recent"
    assert res_off_10d["last_seen_days"] == pytest.approx(10.0, abs=0.01)

    res_off_35d = classify_tg_user_safety(
        types.User(id=5, status=types.UserStatusOffline(was_online=now - timedelta(days=35))),
        max_inactive_days=30,
        now_utc=now,
    )
    assert res_off_35d["safe"] is False
    assert res_off_35d["bucket"] == "stale"
    assert res_off_35d["skip_reason"] == "tg_stale_last_seen:35d"
    assert res_off_35d["last_seen_days"] == pytest.approx(35.0, abs=0.01)

    res_month_ok = classify_tg_user_safety(
        types.User(id=6, status=types.UserStatusLastMonth()),
        max_inactive_days=30,
        now_utc=now,
    )
    assert res_month_ok["safe"] is True
    assert res_month_ok["bucket"] == "last_month"
    assert res_month_ok["priority"] == 25

    res_month_skip = classify_tg_user_safety(
        types.User(id=7, status=types.UserStatusLastMonth()),
        max_inactive_days=14,
        now_utc=now,
    )
    assert res_month_skip["safe"] is False
    assert res_month_skip["bucket"] == "last_month"

    for empty_user in (
        types.User(id=8, status=types.UserStatusEmpty()),
        types.User(id=9, status=None),
    ):
        res_empty = classify_tg_user_safety(empty_user, now_utc=now)
        assert res_empty["safe"] is False
        assert res_empty["bucket"] == "empty"
        assert res_empty["skip_reason"] == "tg_long_time_ago"

    for kwargs, exp_reason in (
        ({"deleted": True}, "tg_deleted_user"),
        ({"bot": True}, "tg_bot_user"),
        ({"scam": True}, "tg_scam_user"),
        ({"fake": True}, "tg_fake_user"),
        ({"restricted": True}, "tg_restricted_user"),
    ):
        res_hard = classify_tg_user_safety(
            types.User(id=10, status=types.UserStatusOnline(expires=now), **kwargs),
            now_utc=now,
        )
        assert res_hard["safe"] is False
        assert res_hard["skip_reason"] == exp_reason
        assert res_hard["priority"] == 0

    # Priority boost: common_chats_count > 0 (+20) and personal_channel (+10)
    full_mock = SimpleNamespace(
        full_user=SimpleNamespace(common_chats_count=3, personal_channel_id=777123)
    )
    res_boosted = classify_tg_user_safety(
        types.User(id=11, status=types.UserStatusRecently()),
        full_user=full_mock,
        now_utc=now,
    )
    assert res_boosted["safe"] is True
    assert res_boosted["common_chats_count"] == 3
    assert res_boosted["has_personal_channel"] is True
    assert res_boosted["priority"] == 85 + 20 + 10


def test_telethon_gateway_inspect_recipient_safety_and_fetch_peer_profile() -> None:
    from telethon.tl import types

    async def _run() -> None:
        gw = TelethonGateway()
        sess = "data/sessions/tg_inspect.session"

        class _MockClient:
            def __init__(self, mode: str):
                self.mode = mode

            def is_connected(self) -> bool:
                return True

            async def get_entity(self, target):
                if self.mode == "timeout":
                    raise TimeoutError("simulated RPC timeout")
                if self.mode == "missing":
                    raise ValueError("Cannot find any entity corresponding to target")
                if self.mode == "flood":
                    from telethon import errors

                    raise errors.FloodWaitError(request=None, capture=45)
                if self.mode == "auth":
                    class AuthKeyUnregistered(Exception):
                        pass

                    raise AuthKeyUnregistered("AUTH_KEY_UNREGISTERED")
                if self.mode == "revoked":
                    class SessionRevoked(Exception):
                        pass

                    raise SessionRevoked("SESSION_REVOKED")
                return types.User(
                    id=555001,
                    first_name="Maya",
                    username="maya_founder",
                    status=types.UserStatusRecently(),
                )

            async def __call__(self, req):
                return SimpleNamespace(
                    full_user=SimpleNamespace(
                        about="Building D2C skincare",
                        common_chats_count=2,
                        personal_channel_id=9001,
                    ),
                    users=[
                        types.User(
                            id=555001,
                            first_name="Maya",
                            username="maya_founder",
                            status=types.UserStatusRecently(),
                        )
                    ],
                    chats=[SimpleNamespace(id=9001, username="mayachannel", title="Maya Lab")],
                )

        async def _fake_open_ok(sp: str):
            return _MockClient("ok"), False

        gw._open = _fake_open_ok  # type: ignore[method-assign]
        gw._clients[sess] = _MockClient("ok")

        insp = await gw.inspect_recipient_safety(sess, "@maya_founder")
        assert insp["safe"] is True
        assert insp["bucket"] == "recently"
        assert insp["priority"] == 115
        assert insp["common_chats_count"] == 2
        assert insp["has_personal_channel"] is True

        prof = await gw.fetch_peer_profile(sess, 555001, username="maya_founder")
        assert prof is not None
        assert prof["username"] == "maya_founder"
        assert prof["status_text"] == "Был(а) недавно"
        assert prof["last_seen_bucket"] == "recently"
        assert prof["last_seen_days"] is None
        assert prof["common_chats_count"] == 2
        assert prof["personal_channel"] == "@mayachannel · Maya Lab"

        # Fail-open on transient TimeoutError and missing-entity lookup errors
        for err_mode in ("timeout", "missing"):
            err_client = _MockClient(err_mode)
            gw._clients[sess] = err_client

            async def _fake_open_err(sp: str, c=err_client):
                return c, False

            gw._open = _fake_open_err  # type: ignore[method-assign]
            fo = await gw.inspect_recipient_safety(sess, "@maya_founder")
            assert fo["safe"] is True
            assert fo["bucket"] == "unknown"
            assert fo["skip_reason"] == ""

        # FloodWaitError & auth errors MUST propagate (and evict client on auth error!)
        for prop_mode in ("flood", "auth", "revoked"):
            prop_client = _MockClient(prop_mode)
            gw._clients[sess] = prop_client

            async def _fake_open_prop(sp: str, c=prop_client):
                return c, False

            gw._open = _fake_open_prop  # type: ignore[method-assign]
            with pytest.raises(Exception):
                await gw.inspect_recipient_safety(sess, "@maya_founder")
            if prop_mode in ("auth", "revoked"):
                assert sess not in gw._clients

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. app/outreach.py Step 1 TG safety gate + Step 2+ follow-up immunity
# ---------------------------------------------------------------------------


def test_outreach_tg_safety_gate_skips_dead_allows_recently_and_never_blocks_followups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telethon.tl import types

    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    monkeypatch.setenv("TG_MAX_INACTIVE_DAYS", "30")
    assert InMemoryTelegramGateway is FakeGateway

    conn = connect(tmp_path / "tg_safety_gate.db")
    init_db(conn)
    try:
        acc_id = _seed_tg_account(conn, phone="+447700900311", username="tg_gate_sender")
        camp = create_campaign(
            conn,
            name="Whales EN Safety Gate — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
                {
                    "step_order": 2,
                    "delay_hours": 24,
                    "template_text": "Quick follow up on organic reels for {company}.",
                },
            ],
        )

        r_empty = _seed_recipient(conn, camp["id"], username="dead_empty_user", company="EmptyCo")
        r_deleted = _seed_recipient(conn, camp["id"], username="dead_deleted_user", company="DeletedCo")
        r_scam = _seed_recipient(conn, camp["id"], username="scam_user_target", company="ScamCo")
        r_stale = _seed_recipient(conn, camp["id"], username="stale_45d_user", company="StaleCo")
        r_recent = _seed_recipient(conn, camp["id"], username="active_recent_user", company="RecentCo")

        # Follow-up recipient (step_idx == 1) whose TG status is Empty/stale MUST still receive follow-up!
        followup_peer_id = 884422
        old_sent = "2026-11-10T10:00:00"
        dlg_cur = conn.execute(
            """
            INSERT INTO dialogs (
                account_id, peer_type, peer_id, username, title,
                last_message_at, last_message_preview, created_at, updated_at
            ) VALUES (?, 'user', ?, 'followup_empty_user', 'Followup', ?, 'Hey', ?, ?)
            """,
            (acc_id, followup_peer_id, old_sent, old_sent, old_sent),
        )
        dlg_id = int(dlg_cur.lastrowid)
        conn.execute(
            """
            INSERT INTO messages (
                dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
            ) VALUES (?, 101, 'out', 'Hey, quick SoftUGC idea', ?, ?, ?)
            """,
            (dlg_id, old_sent, old_sent, old_sent),
        )
        conn.commit()
        r_followup = _seed_recipient(
            conn,
            camp["id"],
            username="followup_empty_user",
            company="FollowupCo",
            telegram_user_id=followup_peer_id,
            assigned_account_id=acc_id,
            sent_account_id=acc_id,
            current_step=1,
            status="in_progress",
            last_sent_at=old_sent,
        )

        now_utc = datetime.now(timezone.utc)
        safety_map = {
            "dead_empty_user": types.User(id=101, status=types.UserStatusEmpty()),
            "dead_deleted_user": types.User(id=102, deleted=True, status=types.UserStatusOnline(expires=now_utc)),
            "scam_user_target": types.User(id=103, scam=True, status=types.UserStatusRecently()),
            "stale_45d_user": types.User(
                id=104,
                status=types.UserStatusOffline(was_online=now_utc - timedelta(days=45)),
            ),
            "active_recent_user": types.User(id=105, status=types.UserStatusRecently()),
            # Even though follow-up user has UserStatusEmpty, step_idx == 1 MUST NOT be blocked!
            "followup_empty_user": types.User(id=followup_peer_id, status=types.UserStatusEmpty()),
            str(followup_peer_id): types.User(id=followup_peer_id, status=types.UserStatusEmpty()),
        }
        gw = InMemoryTelegramGateway(
            recipient_safety=safety_map,
            history={
                followup_peer_id: [
                    {"telegram_message_id": 101, "direction": "out", "text": "Hey, quick SoftUGC idea", "sent_at": old_sent}
                ]
            },
        )

        # First verify dead-only campaign consumes ZERO quota
        camp_dead = create_campaign(
            conn,
            name="Whales EN DeadOnly — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_dead_only = _seed_recipient(conn, camp_dead["id"], username="dead_empty_user", company="DeadOnlyCo")
        res_dead = asyncio.run(run_campaign_batch(conn, camp_dead["id"], gateway=gw, max_send=5))
        assert res_dead["sent"] == 0
        assert len(gw.sent) == 0
        acc_row_after_dead = conn.execute("SELECT sent_today FROM accounts WHERE id = ?", (acc_id,)).fetchone()
        assert int(acc_row_after_dead["sent_today"]) == 0
        dead_only_row = as_dict(
            conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_dead_only,)).fetchone()
        )
        assert dead_only_row["status"] == "failed"
        assert dead_only_row["error_text"] == f"{TG_RECIPIENT_SAFETY_SKIP_PREFIX}:tg_long_time_ago"

        # Now run the mixed campaign (1 follow-up + 4 unsafe Step 1 + 1 UserStatusRecently Step 1)
        res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=10, respect_delays=False))
        assert res["sent"] == 2
        sent_targets = [str(m["peer_id"]).lstrip("@").lower() for m in gw.sent]
        assert str(followup_peer_id) in sent_targets
        assert "active_recent_user" in sent_targets
        assert len(sent_targets) == 2

        for rid, expected_suffix in (
            (r_empty, "tg_long_time_ago"),
            (r_deleted, "tg_deleted_user"),
            (r_scam, "tg_scam_user"),
            (r_stale, "tg_stale_last_seen:"),
        ):
            row = as_dict(
                conn.execute(
                    "SELECT status, current_step, error_text FROM campaign_recipients WHERE id = ?",
                    (rid,),
                ).fetchone()
            )
            assert row["status"] == "failed"
            assert row["current_step"] == 0
            assert (row["error_text"] or "").startswith(f"{TG_RECIPIENT_SAFETY_SKIP_PREFIX}:{expected_suffix}")

        recent_row = as_dict(
            conn.execute("SELECT status, current_step FROM campaign_recipients WHERE id = ?", (r_recent,)).fetchone()
        )
        assert recent_row["status"] == "in_progress"
        assert recent_row["current_step"] == 1

        followup_row = as_dict(
            conn.execute("SELECT status, current_step FROM campaign_recipients WHERE id = ?", (r_followup,)).fetchone()
        )
        assert followup_row["status"] == "completed"
        assert followup_row["current_step"] == 2

        acc_row_final = conn.execute("SELECT sent_today FROM accounts WHERE id = ?", (acc_id,)).fetchone()
        assert int(acc_row_final["sent_today"]) == 2

        # Skipped TG recipients must not leave empty Step 0 dialogs behind
        assert (
            int(
                conn.execute(
                    "SELECT COUNT(*) FROM dialogs WHERE username IN ('dead_empty_user', 'dead_deleted_user', 'scam_user_target', 'stale_45d_user')"
                ).fetchone()[0]
            )
            == 0
        )

        # Verify TG_MAX_INACTIVE_DAYS=14 blocks a 20-day offline user while default 30 allowed it
        monkeypatch.setenv("TG_MAX_INACTIVE_DAYS", "14")
        camp_14d = create_campaign(
            conn,
            name="Whales EN 14d Gate — TG",
            account_ids=[acc_id],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_20d = _seed_recipient(conn, camp_14d["id"], username="offline_20d_user", company="TwentyCo")
        gw_14d = InMemoryTelegramGateway(
            recipient_safety={
                "offline_20d_user": types.User(
                    id=209,
                    status=types.UserStatusOffline(was_online=now_utc - timedelta(days=20)),
                )
            }
        )
        default_safe = asyncio.run(gw_14d.inspect_recipient_safety("data/sessions/x.session", "@unconfigured_user"))
        assert default_safe["safe"] is True
        res_14d = asyncio.run(run_campaign_batch(conn, camp_14d["id"], gateway=gw_14d, max_send=5))
        assert res_14d["sent"] == 0
        row_20d = as_dict(
            conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_20d,)).fetchone()
        )
        assert row_20d["status"] == "failed"
        assert (row_20d["error_text"] or "").startswith(f"{TG_RECIPIENT_SAFETY_SKIP_PREFIX}:tg_stale_last_seen:20d")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. WAHA inspect_whatsapp_contact_waha + WhatsAppGateway.inspect_wa_recipient + outreach
# ---------------------------------------------------------------------------


def test_waha_inspect_whatsapp_contact_tiers_and_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Unregistered phone -> tier='unregistered', zero follow-up contact endpoint calls
    seen_urls: list[str] = []

    def fake_waha_get(url: str, *, params=None, headers=None, timeout=None) -> SimpleNamespace:
        seen_urls.append(url)
        assert timeout == pytest.approx(5.0)
        if url.endswith("/api/contacts/check-exists"):
            phone = (params or {}).get("phone", "")
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "numberExists": phone != "971500000999",
                    "chatId": f"{phone}@c.us" if phone != "971500000999" else "",
                },
            )
        cid = (params or {}).get("contactId", "")
        if cid.startswith("447700900123"):
            if url.endswith("/api/contacts/about"):
                return SimpleNamespace(status_code=200, json=lambda: {"about": "Skincare founder"})
            if url.endswith("/api/contacts/profile-picture"):
                return SimpleNamespace(status_code=200, json=lambda: {"profilePictureURL": "https://cdn.wa/pic.jpg"})
            if url.endswith("/api/contacts"):
                return SimpleNamespace(status_code=200, json=lambda: {"isBusiness": True})
        if cid.startswith("31648462612"):
            if url.endswith("/api/contacts/about"):
                return SimpleNamespace(status_code=200, json=lambda: {"about": "D2C beauty"})
            if url.endswith("/api/contacts/profile-picture"):
                return SimpleNamespace(status_code=200, json=lambda: {"profilePictureURL": None})
            if url.endswith("/api/contacts"):
                return SimpleNamespace(status_code=200, json=lambda: {"isBusiness": False})
        if cid.startswith("491701234567"):
            if url.endswith("/api/contacts/about"):
                raise requests.Timeout("about timeout")
            if url.endswith("/api/contacts/profile-picture"):
                return SimpleNamespace(status_code=500, text="err")
            if url.endswith("/api/contacts"):
                return SimpleNamespace(status_code=200, json=lambda: {"isBusiness": False})
        return SimpleNamespace(status_code=200, json=lambda: {})

    unreg = waha_client.inspect_whatsapp_contact_waha(
        "+971500000999",
        base_url="http://127.0.0.1:3088",
        api_key="k",
        http_get_fn=fake_waha_get,
    )
    assert unreg["registered"] is False
    assert unreg["tier"] == "unregistered"
    assert unreg["checked"] is True
    assert len(seen_urls) == 1

    biz = waha_client.inspect_whatsapp_contact_waha(
        "+44 7700 900123",
        base_url="http://127.0.0.1:3088",
        api_key="k",
        http_get_fn=fake_waha_get,
    )
    assert biz["registered"] is True
    assert biz["tier"] == "business_verified"
    assert biz["is_business"] is True
    assert biz["has_avatar"] is True
    assert biz["about"] == "Skincare founder"

    active = waha_client.inspect_whatsapp_contact_waha(
        "+31648462612",
        base_url="http://127.0.0.1:3088",
        http_get_fn=fake_waha_get,
    )
    assert active["registered"] is True
    assert active["tier"] == "active_profile"
    assert active["is_business"] is False
    assert active["about"] == "D2C beauty"

    minimal = waha_client.inspect_whatsapp_contact_waha(
        "+491701234567",
        base_url="http://127.0.0.1:3088",
        http_get_fn=fake_waha_get,
    )
    assert minimal["registered"] is True
    assert minimal["tier"] == "minimal_registered"
    assert minimal["is_business"] is False

    # WAHA_BASE_URL unset -> fail-open registered=None, tier='unknown', checked=False
    monkeypatch.delenv("WAHA_BASE_URL", raising=False)
    down = waha_client.inspect_whatsapp_contact_waha("+447700900123")
    assert down["registered"] is None
    assert down["tier"] == "unknown"
    assert down["checked"] is False


def test_whatsapp_gateway_inspect_wa_recipient_and_outreach_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from neonize.proto import Neonize_pb2 as pb

    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    db_path = tmp_path / "wa_safety.db"
    conn = connect(db_path)
    init_db(conn)
    sess = make_real_whatsmeow_db(tmp_path / "wa_uk.session", jid="447700900111:1@s.whatsapp.net")
    now = utc_now()
    acc_id = int(
        conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, health, provider, daily_limit, sent_today, sent_date, created_at, updated_at
            ) VALUES ('+447700900111', ?, 'connected', 'active', 'whatsapp', ?, 0, ?, ?, ?)
            """,
            (str(sess), DEFAULT_WA_DAILY_LIMIT, now[:10], now, now),
        ).lastrowid
    )
    conn.commit()

    base_factory, records = make_protocol_wa_client_factory(
        registered_phones={"+447700900501", "+447700900502", "+447700900503", "+447700900504"},
    )

    class _RichWaClient(base_factory):
        async def get_business_profile(self, jid):
            user = getattr(jid, "User", str(jid)).split("@", 1)[0]
            if user == "447700900501":
                return pb.BusinessProfile(Address="London, UK", Email="hi@bizbrand.io")
            return pb.BusinessProfile()

        async def get_profile_picture(self, jid):
            user = getattr(jid, "User", str(jid)).split("@", 1)[0]
            if user == "447700900502":
                return pb.ProfilePictureInfo(URL="https://pps.whatsapp.net/avatar.jpg", ID="pic1")
            if user == "447700900503":
                raise TimeoutError("profile pic timeout")
            return pb.ProfilePictureInfo()

        async def get_user_info(self, *jids):
            jid = jids[0]
            user = getattr(jid, "User", str(jid)).split("@", 1)[0]
            if user == "447700900502":
                return [
                    pb.GetUserInfoSingleReturnFunction(
                        UserInfo=pb.UserInfo(Status="Co-founder @ ActiveBrand")
                    )
                ]
            if user == "447700900503":
                # Empty UserInfo proto (VerifiedName unset) MUST NOT false-positive as business!
                return [pb.GetUserInfoSingleReturnFunction(UserInfo=pb.UserInfo())]
            return []

    gw = WhatsAppGateway(client_factory=_RichWaClient, db_path=db_path)

    async def _check_tiers() -> None:
        r_unreg = await gw.inspect_wa_recipient(str(sess), "+999000777111")
        assert r_unreg["registered"] is False
        assert r_unreg["tier"] == "unregistered"

        r_biz = await gw.inspect_wa_recipient(str(sess), "+447700900501")
        assert r_biz["registered"] is True
        assert r_biz["is_business"] is True
        assert r_biz["tier"] == "business_verified"

        r_active = await gw.inspect_wa_recipient(str(sess), "+447700900502")
        assert r_active["registered"] is True
        assert r_active["is_business"] is False
        assert r_active["has_avatar"] is True
        assert r_active["about"] == "Co-founder @ ActiveBrand"
        assert r_active["tier"] == "active_profile"

        r_min = await gw.inspect_wa_recipient(str(sess), "+447700900503")
        assert r_min["registered"] is True
        assert r_min["is_business"] is False
        assert r_min["tier"] == "minimal_registered"

    asyncio.run(_check_tiers())

    # Outreach Step 1: unregistered WA skipped before send_message without consuming quota; registered IS sent!
    camp = create_campaign(
        conn,
        name="Whales EN WA Safety — WhatsApp",
        account_ids=[acc_id],
        daily_limit=DEFAULT_WA_DAILY_LIMIT,
        status="running",
        segment="whale",
        language="en",
        copy_profile="whale_mass",
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
            {"step_order": 2, "delay_hours": 24, "template_text": "Quick follow up for {company}"},
        ],
    )
    r_unreg_rec = _seed_recipient(
        conn, camp["id"], phone="+999000777111", company="GhostCo", provider="whatsapp"
    )
    r_biz_rec = _seed_recipient(
        conn, camp["id"], phone="+447700900501", company="BizBrand", provider="whatsapp"
    )
    res_out = asyncio.run(
        run_campaign_batch(conn, camp["id"], wa_gateway=gw, max_send=5, respect_delays=False)
    )
    assert res_out["sent"] == 1
    assert len(records["sent_messages"]) == 1
    assert records["sent_messages"][0][0] == "447700900501@s.whatsapp.net"

    unreg_row = as_dict(
        conn.execute("SELECT status, current_step, error_text FROM campaign_recipients WHERE id = ?", (r_unreg_rec,)).fetchone()
    )
    assert unreg_row["status"] == "completed"
    assert unreg_row["current_step"] == 0
    assert (unreg_row["error_text"] or "").startswith(WA_RECIPIENT_UNREGISTERED_SKIP_PREFIX)
    assert "не зарегистрирован" in (unreg_row["error_text"] or "").lower()

    biz_row = as_dict(
        conn.execute("SELECT status, current_step FROM campaign_recipients WHERE id = ?", (r_biz_rec,)).fetchone()
    )
    assert biz_row["status"] == "in_progress"
    assert biz_row["current_step"] == 1

    # Daily quota only incremented by 1 (for BizBrand, NOT GhostCo) and no empty dialog left for GhostCo
    acc_sent = conn.execute("SELECT sent_today FROM accounts WHERE id = ?", (acc_id,)).fetchone()["sent_today"]
    assert int(acc_sent) == 1
    assert (
        int(
            conn.execute(
                "SELECT COUNT(*) FROM dialogs WHERE phone LIKE '%999000777111%'"
            ).fetchone()[0]
        )
        == 0
    )

    # Step 2 follow-up on WA does NOT call inspect_wa_recipient
    wa_inspect_calls: list[str] = []
    orig_inspect = gw.inspect_wa_recipient

    async def _spy_inspect(sp: str, phone: str):
        wa_inspect_calls.append(phone)
        return await orig_inspect(sp, phone)

    monkeypatch.setattr(gw, "inspect_wa_recipient", _spy_inspect)
    res_step2 = asyncio.run(
        run_campaign_batch(conn, camp["id"], wa_gateway=gw, max_send=5, respect_delays=False)
    )
    assert res_step2["sent"] == 1
    assert wa_inspect_calls == []

    # Error 463 during inspect_wa_recipient in run_campaign_batch MUST NOT self-deadlock on SQLite (< 2.0s)
    err463_called: list[str] = []

    class _Err463ProfileClient(base_factory):
        async def get_business_profile(self, jid):
            err463_called.append(str(jid))
            raise RuntimeError("WhatsApp Error 463: timelock")

    gw_463 = WhatsAppGateway(client_factory=_Err463ProfileClient, db_path=db_path)
    r_463_rec = _seed_recipient(
        conn, camp["id"], phone="+447700900504", company="BizBrand463", provider="whatsapp"
    )
    t_start = time.monotonic()
    res_463 = asyncio.run(
        run_campaign_batch(conn, camp["id"], wa_gateway=gw_463, max_send=5, respect_delays=False)
    )
    elapsed_463 = time.monotonic() - t_start
    assert len(err463_called) == 1
    assert elapsed_463 < 2.0, f"SQLite self-deadlock regression: took {elapsed_463:.2f}s"
    assert res_463["sent"] == 0
    assert conn.execute("SELECT health FROM accounts WHERE id = ?", (acc_id,)).fetchone()["health"] == "frozen"
    kv_cd = conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?", (f"account_cooldown_until:{acc_id}",)
    ).fetchone()
    assert kv_cd is not None and float(kv_cd["value"]) > 0
    r_463_row = as_dict(
        conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (r_463_rec,)).fetchone()
    )
    assert r_463_row["status"] == "pending"

    asyncio.run(gw.close_all())
    asyncio.run(gw_463.close_all())
    conn.close()


def test_tg_preflight_skips_synthetic_peer_id_and_unknown_cache_and_surfaces_floodwait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telethon import errors as tl_errors
    from telethon.tl import types

    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    conn = connect(tmp_path / "tg_edge_cases.db")
    init_db(conn)
    try:
        now = utc_now()
        acc1 = int(
            conn.execute(
                """
                INSERT INTO accounts (
                    phone, session_path, status, telegram_user_id, telegram_username,
                    telegram_name, created_at, health, updated_at, daily_limit,
                    sent_today, sent_date, access_scope, provider
                ) VALUES ('+447700900601', 'data/sessions/edge_1.session', 'connected',
                          601001, 'edge_sender_1', 'Edge 1', ?, 'active', ?, 20, 0, ?, 'phone_disposable', 'telegram')
                """,
                (now, now, now[:10]),
            ).lastrowid
        )
        acc2 = int(
            conn.execute(
                """
                INSERT INTO accounts (
                    phone, session_path, status, telegram_user_id, telegram_username,
                    telegram_name, created_at, health, updated_at, daily_limit,
                    sent_today, sent_date, access_scope, provider
                ) VALUES ('+447700900602', 'data/sessions/edge_2.session', 'connected',
                          601002, 'edge_sender_2', 'Edge 2', ?, 'active', ?, 20, 0, ?, 'phone_disposable', 'telegram')
                """,
                (now, now, now[:10]),
            ).lastrowid
        )
        conn.commit()

        # 1) Phone-only TG lead (lead_id=1, no username, no telegram_user_id -> synthetic dialog peer_id 900001)
        camp_pd = create_campaign(
            conn,
            name="Whales EN PhoneOnly — TG",
            account_ids=[acc1],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_phone_only = _seed_recipient(
            conn,
            camp_pd["id"],
            username=None,
            phone="+447700900888",
            company="PhoneOnlyCo",
            telegram_user_id=None,
        )

        req_targets_seen: list[str] = []
        safety_targets_seen: list[str] = []

        class _SpyGateway(InMemoryTelegramGateway):
            async def get_requirements_to_contact(self, session_path: str, usernames_or_peers: list[str]):
                req_targets_seen.extend(str(x) for x in usernames_or_peers)
                return await super().get_requirements_to_contact(session_path, usernames_or_peers)

            async def inspect_recipient_safety(self, session_path: str, target, *, max_inactive_days: int = 30):
                safety_targets_seen.append(str(target))
                return await super().inspect_recipient_safety(
                    session_path, target, max_inactive_days=max_inactive_days
                )

        gw_pd = _SpyGateway(
            recipient_safety={"900001": types.User(id=900001, deleted=True)},
            phone_contacts={"+447700900888": {"telegram_user_id": 777888999, "username": "resolved_phone_user"}},
        )
        res_pd = asyncio.run(run_campaign_batch(conn, camp_pd["id"], gateway=gw_pd, max_send=5))
        assert res_pd["sent"] == 1
        assert "900001" not in req_targets_seen
        assert "900001" not in safety_targets_seen
        assert as_dict(
            conn.execute("SELECT status, current_step FROM campaign_recipients WHERE id = ?", (r_phone_only,)).fetchone()
        )["current_step"] == 1

        # 2) Unknown safety result on acc1 MUST NOT poison cache for acc2; FloodWait rotates cleanly!
        camp_rot = create_campaign(
            conn,
            name="Whales EN Rotation — TG",
            account_ids=[acc1, acc2],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_rot = _seed_recipient(
            conn,
            camp_rot["id"],
            username="rot_target_user",
            company="RotCo",
            assigned_account_id=acc1,
        )
        inspect_calls_by_sess: list[tuple[str, str]] = []

        class _TransientUnknownThenFloodGateway(InMemoryTelegramGateway):
            async def inspect_recipient_safety(self, session_path: str, target, *, max_inactive_days: int = 30):
                inspect_calls_by_sess.append((session_path, str(target)))
                if "edge_1" in session_path:
                    return {"safe": True, "bucket": "unknown", "skip_reason": ""}
                return {"safe": False, "bucket": "empty", "skip_reason": "tg_long_time_ago"}

            async def send_message(self, session_path: str, peer_id, text: str, reply_to=None, image_path=None, schedule_date=None):
                if "edge_1" in session_path:
                    raise tl_errors.FloodWaitError(request=None, capture=120)
                return await super().send_message(
                    session_path, peer_id, text, reply_to=reply_to, image_path=image_path, schedule_date=schedule_date
                )

        gw_rot = _TransientUnknownThenFloodGateway()
        res_rot = asyncio.run(run_campaign_batch(conn, camp_rot["id"], gateway=gw_rot, max_send=5))
        assert res_rot["sent"] == 0
        assert len(inspect_calls_by_sess) == 2
        assert "edge_1" in inspect_calls_by_sess[0][0]
        assert "edge_2" in inspect_calls_by_sess[1][0]
        rot_row = as_dict(
            conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (r_rot,)).fetchone()
        )
        assert rot_row["status"] == "failed"
        assert rot_row["error_text"] == f"{TG_RECIPIENT_SAFETY_SKIP_PREFIX}:tg_long_time_ago"

        # 3) FloodWaitError raised directly inside inspect_recipient_safety puts acc3 on cooldown & keeps recipient pending!
        acc3 = int(
            conn.execute(
                """
                INSERT INTO accounts (
                    phone, session_path, status, telegram_user_id, telegram_username,
                    telegram_name, created_at, health, updated_at, daily_limit,
                    sent_today, sent_date, access_scope, provider
                ) VALUES ('+447700900603', 'data/sessions/edge_3.session', 'connected',
                          601003, 'edge_sender_3', 'Edge 3', ?, 'active', ?, 20, 0, ?, 'workspace', 'telegram')
                """,
                (now, now, now[:10]),
            ).lastrowid
        )
        conn.commit()
        camp_fw = create_campaign(
            conn,
            name="Whales EN SafetyFW — TG",
            account_ids=[acc3],
            daily_limit=20,
            status="running",
            segment="whale",
            language="en",
            copy_profile="whale_mass",
            steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
        )
        r_fw = _seed_recipient(conn, camp_fw["id"], username="fw_insp_user", company="FwInspCo")

        class _FloodDuringSafetyGateway(InMemoryTelegramGateway):
            async def inspect_recipient_safety(self, session_path: str, target, *, max_inactive_days: int = 30):
                raise tl_errors.FloodWaitError(request=None, capture=180)

        res_fw = asyncio.run(
            run_campaign_batch(conn, camp_fw["id"], gateway=_FloodDuringSafetyGateway(), max_send=5)
        )
        assert res_fw["sent"] == 0
        fw_rec_row = as_dict(
            conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (r_fw,)).fetchone()
        )
        assert fw_rec_row["status"] == "pending"
        fw_cd = conn.execute(
            "SELECT value FROM kv_settings WHERE key = ?", (f"account_cooldown_until:{acc3}",)
        ).fetchone()
        assert fw_cd is not None and float(fw_cd["value"]) > 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Static AST safety invariant: zero subscribe_presence in WA modules
# ---------------------------------------------------------------------------


def test_whatsapp_modules_never_use_subscribe_presence() -> None:
    for rel_path in ("app/whatsapp_gateway.py", "leadgen/waha_client.py", "app/outreach.py"):
        fpath = WORKTREE_ROOT / rel_path
        src = fpath.read_text(encoding="utf-8")
        assert "subscribe_presence" not in src, f"Forbidden subscribe_presence found in {rel_path}"
        tree = ast.parse(src, filename=str(fpath))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id != "subscribe_presence"
            elif isinstance(node, ast.Attribute):
                assert node.attr != "subscribe_presence"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert "subscribe_presence" not in node.value
