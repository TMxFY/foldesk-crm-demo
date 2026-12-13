import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from telethon.tl.functions import users as tl_users
from telethon.tl.functions.contacts import ImportContactsRequest
from telethon.tl.types import (
    Channel,
    Chat,
    InputPeerUser,
    RequirementToContactEmpty,
    RequirementToContactPaidMessages,
    RequirementToContactPremium,
    User,
)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.accounts import (  # noqa: E402
    _public,
    acquire_single_session_lease,
    check_single_session_lease,
    compute_account_pool_summary,
    release_single_session_lease,
)
from app.db import as_dict, connect, init_db, utc_now, utc_today  # noqa: E402
from app.telegram_gateway import (
    GatewayError,
    TelethonGateway,
    parse_contact_requirement_error,
)
from tests.fake_gateway import FakeGateway
from app.tg_outreach_guards import (  # noqa: E402
    build_account_pool_health_matrix,
    classify_account_sim_geo,
    detect_and_cooldown_unread_drop,
    evaluate_contact_requirement,
    failover_dead_account_pending,
    is_account_geo_allowed_for_campaign,
    is_phone_direct_allowed_on_account,
    is_private_human_tg_target,
    plan_a2a_warmup_pairs,
)


@pytest.fixture
def db_conn(tmp_path: Path):
    db_path = tmp_path / "wave_c_tg_guards.db"
    conn = connect(db_path)
    init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


def _insert_account(
    conn,
    *,
    phone: str,
    session_path: str,
    status: str = "connected",
    health: str = "active",
    daily_limit: int = 20,
    sent_today: int = 0,
    sent_date: str | None = None,
    created_at: str | None = None,
    access_scope: str = "workspace",
    provider: str = "telegram",
    tg_uid: int | None = None,
    tg_username: str | None = None,
    proxy_url: str | None = None,
    last_error: str | None = None,
) -> int:
    now = utc_now()
    eff_created = created_at or now
    eff_sent_date = sent_date or utc_today()
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id, telegram_username, telegram_name,
            created_at, health, last_error, updated_at, daily_limit, sent_today, sent_date,
            proxy_url, access_scope, provider
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            phone,
            session_path,
            status,
            tg_uid,
            tg_username,
            tg_username or phone,
            eff_created,
            health,
            last_error,
            now,
            daily_limit,
            sent_today,
            eff_sent_date,
            proxy_url,
            access_scope,
            provider,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def _insert_campaign(
    conn,
    *,
    name: str,
    account_ids: list[int],
    language: str = "en",
    segment: str = "whale",
) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO campaigns (
            name, account_id, account_ids_json, daily_limit, status,
            segment, language, created_at, updated_at
        ) VALUES (?, ?, ?, 50, 'running', ?, ?, ?, ?)
        """,
        (
            name,
            account_ids[0] if account_ids else None,
            json.dumps(account_ids),
            segment,
            language,
            now,
            now,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_classify_account_sim_geo_all_buckets() -> None:
    assert classify_account_sim_geo("+7 999 123-45-67") == "CIS"
    assert classify_account_sim_geo("0077011234567") == "CIS"
    assert classify_account_sim_geo("+375 29 1234567") == "CIS"
    assert classify_account_sim_geo("+90 532 123 4567") == "TR"
    assert classify_account_sim_geo("+998 90 123 4567") == "UZ"
    assert classify_account_sim_geo("+1 (415) 555-0199") == "US"
    assert classify_account_sim_geo("+44 7911 123456") == "EU"
    assert classify_account_sim_geo("+49 151 12345678") == "EU"
    assert classify_account_sim_geo("+33 6 12 34 56 78") == "EU"
    assert classify_account_sim_geo("+34 612 345 678") == "EU"
    assert classify_account_sim_geo("+31 6 12345678") == "EU"
    assert classify_account_sim_geo("+48 501 123 456") == "EU"
    assert classify_account_sim_geo("+381 64 1234567") == "EU"
    assert classify_account_sim_geo("+971 50 123 4567") == "MENA"
    assert classify_account_sim_geo("+966 50 123 4567") == "MENA"
    assert classify_account_sim_geo("+974 3312 3456") == "MENA"
    assert classify_account_sim_geo("+965 5012 3456") == "MENA"
    assert classify_account_sim_geo("+888 0123 4567") == "FRAGMENT"
    assert classify_account_sim_geo("+81 90 1234 5678") == "OTHER"
    assert classify_account_sim_geo(None) == "OTHER"
    assert classify_account_sim_geo("") == "OTHER"


def test_cis_geo_guard_blocks_en_gcc_unless_explicit_override() -> None:
    ru_acc = {"id": 1, "phone": "+79991112233"}
    by_acc = {"id": 2, "phone": "+375291112233"}
    tr_acc = {"id": 3, "phone": "+905321112233"}
    eu_acc = {"id": 4, "phone": "+447911112233"}

    en_camp = {"name": "Whales EN", "language": "en"}
    gcc_camp = {"name": "GCC / MENA Brands", "language": "ar"}
    en_blocked = {"name": "Whales EN", "language": "en", "block_cis_sim_for_en": True}
    gcc_blocked = {"name": "GCC / MENA Brands", "language": "ar", "block_cis_sim_for_en": True}
    en_by_name_blocked = {"name": "Whales EN Sprint", "language": "", "block_cis_sim_for_en": True}
    ru_camp = {"name": "RU Founders", "language": "ru", "block_cis_sim_for_en": True}
    en_override = {
        "name": "Whales EN",
        "language": "en",
        "block_cis_sim_for_en": True,
        "allow_cis_sim_for_en": True,
    }

    # +7 / +375 CIS SIMs are allowed by default across EN & GCC campaigns
    assert is_account_geo_allowed_for_campaign(ru_acc, en_camp) == (True, "geo_ok:CIS")
    assert is_account_geo_allowed_for_campaign(by_acc, gcc_camp) == (True, "geo_ok:CIS")

    # Explicit opt-in block_cis_sim_for_en blocks EN/GCC unless allow_cis_sim_for_en overrides
    ok, reason = is_account_geo_allowed_for_campaign(ru_acc, en_blocked)
    assert ok is False
    assert "cis" in reason

    ok_by, _ = is_account_geo_allowed_for_campaign(by_acc, gcc_blocked)
    assert ok_by is False

    ok_name, _ = is_account_geo_allowed_for_campaign(ru_acc, en_by_name_blocked)
    assert ok_name is False

    assert is_account_geo_allowed_for_campaign(ru_acc, ru_camp)[0] is True
    assert is_account_geo_allowed_for_campaign(ru_acc, en_override)[0] is True
    assert is_account_geo_allowed_for_campaign(tr_acc, en_blocked)[0] is True
    assert is_account_geo_allowed_for_campaign(eu_acc, gcc_blocked)[0] is True


def test_is_private_human_tg_target_hard_gate() -> None:
    # Real human User (note: blue-check verified=False MUST remain allowed!)
    human_user = User(id=551234, access_hash=999, first_name="Alex", username="alex_founder", verified=False)
    assert is_private_human_tg_target(human_user)[0] is True
    assert is_private_human_tg_target({"username": "@alex_founder", "telegram_user_id": 551234, "peer_type": "user"})[0] is True

    # Reject Telethon Channel, Chat, Bot, Deleted, Self
    channel = Channel(
        id=100999,
        title="FundingTraders",
        photo=None,
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        broadcast=True,
    )
    chat = Chat(
        id=200999,
        title="Founders Group",
        photo=None,
        participants_count=42,
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        version=1,
    )
    bot_user = User(id=300999, access_hash=1, bot=True, username="helper_bot")
    deleted_user = User(id=400999, access_hash=2, deleted=True)
    self_user = User(id=500999, access_hash=3, is_self=True, username="me_myself")

    assert is_private_human_tg_target(channel) == (False, "blocked_non_private_chat")
    assert is_private_human_tg_target(chat) == (False, "blocked_non_private_chat")
    assert is_private_human_tg_target(bot_user) == (False, "blocked_bot")
    assert is_private_human_tg_target(deleted_user) == (False, "blocked_deleted_account")
    assert is_private_human_tg_target(self_user) == (False, "blocked_service_or_self")

    # Reject metadata dicts: channels, megagroups, bots, community handles, invite links, unverified guesses
    for bad_meta in [
        {"peer_type": "channel", "username": "fundingtraders"},
        {"peer_type": "chat", "is_group": True},
        {"megagroup": True, "username": "founders"},
        {"broadcast": True, "username": "news"},
        {"telegram_user_id": -1001999888777},
        {"peer_id": 777000},
        {"username": "support_bot"},
        {"username": "PivexFundedOfficialCommunity"},
        {"tg_link": "https://t.me/+AbCdEf123456"},
        {"tg_link": "https://t.me/joinchat/XYZ123"},
        {"tg_link": "https://t.me/c/1234567/10"},
        {"username": "nate_herk", "is_guessed": True},
        {"username": "nate_herk", "username_source": "heuristic"},
        {"username": "nate_herk", "username_verified": False},
        {"deleted": True, "telegram_user_id": 888},
        {},
    ]:
        ok, reason = is_private_human_tg_target(bad_meta)
        assert ok is False, f"Expected reject for {bad_meta!r}, got ok=True"
        assert reason.startswith("blocked_")


def test_evaluate_contact_requirement_enforces_zero_dollar_stars_policy() -> None:
    assert evaluate_contact_requirement({"kind": "free", "stars_amount": 0}) == {
        "action": "send",
        "reason": "free_contact",
        "stars_amount": 0,
    }
    assert evaluate_contact_requirement({"kind": "unknown", "stars_amount": 0}) == {
        "action": "send",
        "reason": "requirement_unknown_fallback_send",
        "stars_amount": 0,
    }
    assert evaluate_contact_requirement({"kind": "premium_only", "stars_amount": 0}) == {
        "action": "require_premium",
        "reason": "tg_premium_required",
        "stars_amount": 0,
    }
    res_stars = evaluate_contact_requirement({"kind": "paid_stars", "stars_amount": 50})
    assert res_stars == {
        "action": "reroute_multichannel",
        "reason": "tg_paid_stars_rerouted",
        "stars_amount": 50,
    }
    # Even if kind claims "free", any positive stars_amount MUST reroute and NEVER send/spend Stars
    res_forced = evaluate_contact_requirement({"kind": "free", "stars_amount": 10})
    assert res_forced["action"] == "reroute_multichannel"
    assert res_forced["stars_amount"] == 10


def test_is_phone_direct_allowed_only_on_phone_disposable() -> None:
    assert is_phone_direct_allowed_on_account({"id": 1, "access_scope": "phone_disposable"})[0] is True
    assert is_phone_direct_allowed_on_account({"id": 2, "access_scope": "workspace"})[0] is False
    assert is_phone_direct_allowed_on_account({"id": 3, "access_scope": "outreach"})[0] is False
    assert is_phone_direct_allowed_on_account({"id": 4})[0] is False
    assert is_phone_direct_allowed_on_account(None)[0] is False


def test_failover_dead_account_pending_atomic_geo_and_daily_limits(db_conn) -> None:
    today = utc_today()
    now = utc_now()

    dead_acc = _insert_account(db_conn, phone="+905320000001", session_path="data/sessions/dead.session", health="unauthorized", daily_limit=20)
    tr_ok = _insert_account(db_conn, phone="+905320000002", session_path="data/sessions/tr_ok.session", health="active", daily_limit=4, sent_today=2, sent_date=today)
    eu_ok = _insert_account(db_conn, phone="+447911000003", session_path="data/sessions/eu_ok.session", health="active", daily_limit=3, sent_today=2, sent_date=today)
    cis_blocked = _insert_account(db_conn, phone="+79990000004", session_path="data/sessions/cis_en.session", health="active", daily_limit=20, sent_today=0, sent_date=today)
    frozen_acc = _insert_account(db_conn, phone="+14155550005", session_path="data/sessions/frozen.session", health="frozen", daily_limit=20, sent_today=0, sent_date=today)
    outside_acc = _insert_account(db_conn, phone="+34612000006", session_path="data/sessions/outside.session", health="active", daily_limit=20, sent_today=0, sent_date=today)

    cid = _insert_campaign(
        db_conn,
        name="Whales EN",
        account_ids=[dead_acc, tr_ok, eu_ok, cis_blocked, frozen_acc],
        language="en",
    )

    # With explicit opt-in CIS block on EN campaign:
    # tr_ok has remaining=2, eu_ok has remaining=1 -> total healthy geo-eligible capacity = 3!
    # 4th pending recipient must stay unassigned on dead_acc (respecting daily limits).
    db_conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES (?, '1', ?)",
        (f"campaign_block_cis_sim:{cid}", now),
    )
    pending_ids = []
    for idx in range(1, 5):
        cur = db_conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, assigned_account_id, username, name,
                current_step, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 0, 'pending', ?, ?)
            """,
            (cid, dead_acc, f"whale_{idx}", f"Whale {idx}", now, now),
        )
        pending_ids.append(int(cur.lastrowid))

    # Insert a step-1 follow-up (in_progress) assigned & sent by dead_acc -> MUST NEVER be reassigned!
    cur_fu = db_conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, assigned_account_id, sent_account_id, username, name,
            current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, 'warm_lead_fu', 'Warm Lead', 1, 'in_progress', ?, ?, ?)
        """,
        (cid, dead_acc, dead_acc, now, now, now),
    )
    fu_id = int(cur_fu.lastrowid)
    db_conn.commit()

    res = failover_dead_account_pending(db_conn, dead_acc, now_iso=now)
    assert res["ok"] is True
    assert res["dead_account_id"] == dead_acc
    assert res["reassigned"] == 3
    assert res["unassigned"] == 1
    assert res["skipped_followups"] == 1
    assert res["by_target_account"][tr_ok] == 2
    assert res["by_target_account"][eu_ok] == 1
    assert cis_blocked not in res["by_target_account"]
    assert frozen_acc not in res["by_target_account"]
    assert outside_acc not in res["by_target_account"]

    # Verify DB state: follow-up stayed pinned to dead_acc
    fu_row = as_dict(db_conn.execute("SELECT * FROM campaign_recipients WHERE id = ?", (fu_id,)).fetchone())
    assert fu_row["assigned_account_id"] == dead_acc
    assert fu_row["sent_account_id"] == dead_acc
    assert fu_row["current_step"] == 1

    # Verify remaining pending recipient stayed on dead_acc
    still_on_dead = db_conn.execute(
        "SELECT COUNT(*) FROM campaign_recipients WHERE assigned_account_id = ? AND current_step = 0",
        (dead_acc,),
    ).fetchone()[0]
    assert still_on_dead == 1

    # Removing opt-in block restores default-allow behavior so +7 CIS account picks up the 4th pending recipient
    db_conn.execute("DELETE FROM kv_settings WHERE key = ?", (f"campaign_block_cis_sim:{cid}",))
    db_conn.commit()
    res_default = failover_dead_account_pending(db_conn, dead_acc, now_iso=now)
    assert res_default["ok"] is True
    assert res_default["reassigned"] == 1
    assert res_default["by_target_account"][cis_blocked] == 1
    assert (
        db_conn.execute(
            "SELECT COUNT(*) FROM campaign_recipients WHERE assigned_account_id = ? AND current_step = 0",
            (dead_acc,),
        ).fetchone()[0]
        == 0
    )


def test_health_matrix_and_unread_drop_detector_sets_72h_cooldown(db_conn) -> None:
    from app.funnel_analytics import ensure_funnel_columns

    # Bare init_db (before read_outbox_max_id column exists) must still work cleanly
    empty_matrix = build_account_pool_health_matrix(db_conn, days=7)
    assert empty_matrix["accounts"] == []
    assert empty_matrix["pool_median_read_rate_pct"] == 0.0
    assert empty_matrix["auto_paused_ids"] == []

    ensure_funnel_columns(db_conn)
    now_dt = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S")
    recent_iso = (now_dt - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")
    old_created = (now_dt - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")

    a1 = _insert_account(db_conn, phone="+905321000001", session_path="data/sessions/m1.session", created_at=old_created)
    a2 = _insert_account(db_conn, phone="+447911000002", session_path="data/sessions/m2.session", created_at=old_created)
    a3 = _insert_account(db_conn, phone="+14155550003", session_path="data/sessions/m3.session", created_at=old_created)
    a_shadow = _insert_account(
        db_conn,
        phone="+79990000004",
        session_path="data/sessions/m4.session",
        created_at=old_created,
        last_error="@SpamBot: limited until tomorrow",
    )
    a_lowvol = _insert_account(db_conn, phone="+971501000005", session_path="data/sessions/m5.session", created_at=now_iso)

    cid = _insert_campaign(db_conn, name="Pool Test", account_ids=[a1, a2, a3, a_shadow, a_lowvol])

    def _seed_sends(acc_id: int, total: int, read_n: int, pos_reply_n: int = 0, neg_reply_n: int = 0):
        for idx in range(total):
            peer_id = acc_id * 10000 + idx + 1
            is_pos = idx < pos_reply_n
            is_neg = pos_reply_n <= idx < (pos_reply_n + neg_reply_n)
            is_reply = is_pos or is_neg
            is_read = idx < read_n or is_reply

            lead_status = "talking" if is_pos else ("not_interested" if is_neg else "new")
            cur_l = db_conn.execute(
                """
                INSERT INTO leads (account_id, telegram_user_id, username, name, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (acc_id, peer_id, f"lead_{peer_id}", f"Lead {peer_id}", lead_status, recent_iso, recent_iso),
            )
            lid = int(cur_l.lastrowid)
            cur_d = db_conn.execute(
                """
                INSERT INTO dialogs (
                    account_id, peer_type, peer_id, username, title, is_group,
                    last_message_at, last_from_peer, lead_id, read_outbox_max_id, created_at, updated_at
                ) VALUES (?, 'user', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acc_id,
                    peer_id,
                    f"lead_{peer_id}",
                    f"Lead {peer_id}",
                    recent_iso,
                    1 if is_reply else 0,
                    lid,
                    100 if is_read else 0,
                    recent_iso,
                    recent_iso,
                ),
            )
            did = int(cur_d.lastrowid)
            db_conn.execute(
                """
                INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
                VALUES (?, 100, 'out', 'SoftUGC pitch', ?, ?, ?)
                """,
                (did, recent_iso, recent_iso, recent_iso),
            )
            if is_reply:
                reply_txt = "Sure, send demo reels!" if is_pos else "Not interested, stop messaging"
                db_conn.execute(
                    """
                    INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
                    VALUES (?, 101, 'in', ?, ?, ?, ?)
                    """,
                    (did, reply_txt, recent_iso, recent_iso, recent_iso),
                )
            db_conn.execute(
                """
                INSERT INTO campaign_recipients (
                    campaign_id, lead_id, assigned_account_id, sent_account_id, telegram_user_id,
                    username, current_step, status, last_sent_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    cid,
                    lid,
                    acc_id,
                    acc_id,
                    peer_id,
                    f"lead_{peer_id}",
                    "replied" if is_reply else "in_progress",
                    recent_iso,
                    recent_iso,
                    recent_iso,
                ),
            )
        db_conn.commit()

    # 3 healthy accounts: 60%, 60%, 50% read rate; 1 shadowbanned: 10% read rate; 1 low-volume: 0% on 5 sends
    _seed_sends(a1, total=20, read_n=12, pos_reply_n=3, neg_reply_n=1)
    _seed_sends(a2, total=20, read_n=12, pos_reply_n=2, neg_reply_n=0)
    _seed_sends(a3, total=20, read_n=10, pos_reply_n=1, neg_reply_n=0)
    _seed_sends(a_shadow, total=20, read_n=2, pos_reply_n=0, neg_reply_n=0)
    _seed_sends(a_lowvol, total=5, read_n=0, pos_reply_n=0, neg_reply_n=0)

    flagged = detect_and_cooldown_unread_drop(
        db_conn, min_sends=15, drop_ratio=0.50, cooldown_hours=72, now_iso=now_iso
    )
    assert flagged == [a_shadow]

    # Verify 72h account_cooldown_until:<id> written to kv_settings
    cd_row = db_conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?", (f"account_cooldown_until:{a_shadow}",)
    ).fetchone()
    assert cd_row is not None
    cd_ts = float(cd_row[0])
    assert cd_ts == pytest.approx(now_dt.timestamp() + 72 * 3600.0, abs=2.0)

    # Low-volume account must NOT be cooled down
    low_cd = db_conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?", (f"account_cooldown_until:{a_lowvol}",)
    ).fetchone()
    assert low_cd is None

    matrix = build_account_pool_health_matrix(db_conn, days=7, now_iso=now_iso)
    # Median across established (>=15 sends) accounts [10.0, 50.0, 60.0, 60.0] = 55.0%
    assert matrix["pool_median_read_rate_pct"] == 55.0
    assert matrix["auto_paused_ids"] == [a_shadow]

    by_id = {row["account_id"]: row for row in matrix["accounts"]}
    assert by_id[a1]["sim_geo"] == "TR"
    assert by_id[a1]["sent_7d"] == 20
    assert by_id[a1]["read_7d"] == 12
    assert by_id[a1]["read_rate_pct"] == 60.0
    assert by_id[a1]["reply_7d"] == 4
    assert by_id[a1]["positive_reply_7d"] == 3
    assert by_id[a1]["unread_drop_flagged"] is False

    assert by_id[a_shadow]["sim_geo"] == "CIS"
    assert by_id[a_shadow]["read_rate_pct"] == 10.0
    assert by_id[a_shadow]["spambot_hits"] >= 1
    assert by_id[a_shadow]["unread_drop_flagged"] is True
    assert by_id[a_shadow]["cooldown_until"] is not None

    # Pool summary also sees the cooldown automatically
    pool_sum = compute_account_pool_summary(db_conn, now_epoch=now_dt.timestamp())
    assert pool_sum["cooldown_accounts"] == 1


def test_plan_a2a_warmup_pairs(db_conn) -> None:
    now_dt = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S")
    w_created = (now_dt - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
    m_created = (now_dt - timedelta(days=25)).strftime("%Y-%m-%dT%H:%M:%S")

    w1 = _insert_account(db_conn, phone="+905321110001", session_path="data/sessions/w1.session", created_at=w_created, tg_uid=11, tg_username="warm1")
    w2 = _insert_account(db_conn, phone="+447911110002", session_path="data/sessions/w2.session", created_at=w_created, tg_uid=12, tg_username="warm2")
    w_frozen = _insert_account(db_conn, phone="+346121110003", session_path="data/sessions/wf.session", created_at=w_created, health="frozen", tg_uid=13)
    m1 = _insert_account(db_conn, phone="+14155550011", session_path="data/sessions/m1.session", created_at=m_created, tg_uid=21, tg_username="mature1")
    m2 = _insert_account(db_conn, phone="+971501110012", session_path="data/sessions/m2.session", created_at=m_created, tg_uid=22, tg_username="mature2")

    pairs = plan_a2a_warmup_pairs(db_conn, max_pairs=5, now_iso=now_iso)
    assert len(pairs) == 2
    assert {p["warmup_account_id"] for p in pairs} == {w1, w2}
    assert {p["partner_account_id"] for p in pairs} == {m1, m2}
    assert all(p["warmup_account_id"] != p["partner_account_id"] for p in pairs)
    assert all(p["partner_is_mature"] is True for p in pairs)
    assert all(p["warmup_account_id"] != w_frozen for p in pairs)

    # Respects max_pairs
    assert len(plan_a2a_warmup_pairs(db_conn, max_pairs=1, now_iso=now_iso)) == 1


def test_telethon_gateway_get_requirements_to_contact_and_error_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run():
        gw = TelethonGateway()
        sess = "data/sessions/acc_req_test.session"

        class _ReqMockClient:
            def __init__(self, *, mode: str = "normal"):
                self.mode = mode
                self.req_calls = 0

            async def get_input_entity(self, target):
                t = str(target).lstrip("@").lower()
                mapping = {
                    "free_lead": InputPeerUser(user_id=101, access_hash=11),
                    "prem_lead": InputPeerUser(user_id=102, access_hash=22),
                    "stars_lead": InputPeerUser(user_id=103, access_hash=33),
                }
                return mapping[t]

            async def __call__(self, req):
                self.req_calls += 1
                if self.mode == "allow_payment_err":
                    raise RuntimeError("RPCError 403: ALLOW_PAYMENT_REQUIRED_35")
                if self.mode == "premium_err":
                    raise RuntimeError("PrivacyPremiumRequiredError: PRIVACY_PREMIUM_REQUIRED")
                return [
                    RequirementToContactEmpty(),
                    RequirementToContactPremium(),
                    RequirementToContactPaidMessages(stars_amount=25),
                ]

        client_ok = _ReqMockClient(mode="normal")

        async def _fake_open(_sp: str):
            return client_ok, False

        gw._open = _fake_open  # type: ignore[method-assign]

        res = await gw.get_requirements_to_contact(
            sess, ["@free_lead", "@prem_lead", "@stars_lead", "@helper_bot"]
        )
        assert res["@free_lead"] == {"kind": "free", "stars_amount": 0}
        assert res["@prem_lead"] == {"kind": "premium_only", "stars_amount": 0}
        assert res["@stars_lead"] == {"kind": "paid_stars", "stars_amount": 25}
        assert res["@helper_bot"]["kind"] == "unknown"
        assert res["@helper_bot"]["error_tag"] == "blocked_bot"
        assert client_ok.req_calls == 1

        # Error tag parsing: ALLOW_PAYMENT_REQUIRED_35
        client_pay = _ReqMockClient(mode="allow_payment_err")

        async def _fake_open_pay(_sp: str):
            return client_pay, False

        gw._open = _fake_open_pay  # type: ignore[method-assign]
        res_pay = await gw.get_requirements_to_contact(sess, ["@stars_lead"])
        assert res_pay["@stars_lead"] == {
            "kind": "paid_stars",
            "stars_amount": 35,
            "error_tag": "ALLOW_PAYMENT_REQUIRED_35",
        }

        # Error tag parsing: PRIVACY_PREMIUM_REQUIRED
        client_prem = _ReqMockClient(mode="premium_err")

        async def _fake_open_prem(_sp: str):
            return client_prem, False

        gw._open = _fake_open_prem  # type: ignore[method-assign]
        res_prem = await gw.get_requirements_to_contact(sess, ["@prem_lead"])
        assert res_prem["@prem_lead"] == {
            "kind": "premium_only",
            "stars_amount": 0,
            "error_tag": "PRIVACY_PREMIUM_REQUIRED",
        }

        # Graceful fallback when GetRequirementsToContactRequest is absent in TL layer
        monkeypatch.setattr(tl_users, "GetRequirementsToContactRequest", None)
        res_absent = await gw.get_requirements_to_contact(sess, ["@free_lead"])
        assert res_absent == {"@free_lead": {"kind": "unknown", "stars_amount": 0}}

    asyncio.run(_run())

    assert parse_contact_requirement_error("ALLOW_PAYMENT_REQUIRED_75") == {
        "kind": "paid_stars",
        "stars_amount": 75,
        "error_tag": "ALLOW_PAYMENT_REQUIRED_75",
    }
    assert parse_contact_requirement_error("PRIVACY_PREMIUM_REQUIRED") == {
        "kind": "premium_only",
        "stars_amount": 0,
        "error_tag": "PRIVACY_PREMIUM_REQUIRED",
    }


def test_send_message_private_dm_only_gate_and_phone_import_guard() -> None:
    async def _run():
        gw = TelethonGateway()
        sess = "data/sessions/acc_dm_gate.session"

        class _EntityGateClient:
            def __init__(self, entities: dict):
                self.entities = entities
                self.sent_calls: list = []
                self.import_calls = 0

            async def get_entity(self, target):
                return self.entities[target]

            async def send_message(self, target, body, **kwargs):
                self.sent_calls.append((target, body))
                return SimpleNamespace(
                    id=501,
                    message=body,
                    date=datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),
                )

            async def __call__(self, req):
                if isinstance(req, ImportContactsRequest):
                    self.import_calls += 1
                return SimpleNamespace(users=[], imported=[])

        channel_ent = Channel(
            id=99001,
            title="Public Channel",
            photo=None,
            date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            broadcast=True,
        )
        chat_ent = Chat(
            id=99002,
            title="Group Chat",
            photo=None,
            participants_count=10,
            date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            version=1,
        )
        bot_ent = User(id=99003, access_hash=1, bot=True, username="notifier")
        human_ent = User(id=99004, access_hash=2, first_name="Kate", username="kate_ceo")

        mock_client = _EntityGateClient(
            {
                "@fundingtraders": channel_ent,
                "@founders_group": chat_ent,
                99003: bot_ent,
                "@kate_ceo": human_ent,
            }
        )

        async def _fake_open(_sp: str):
            return mock_client, False

        gw._open = _fake_open  # type: ignore[method-assign]

        # Must reject Channel, Chat, Bot, negative peer_id, and *bot handle BEFORE SendMessageRequest
        for bad_target in ["@fundingtraders", "@founders_group", 99003, -1001234567890, "@some_bot"]:
            with pytest.raises(GatewayError, match="blocked_non_private_chat") as exc_info:
                await gw.send_message(sess, bad_target, "Hello SoftUGC")
            assert exc_info.value.error == "blocked_non_private_chat"
        assert mock_client.sent_calls == []

        # Valid human User succeeds
        ok_res = await gw.send_message(sess, "@kate_ceo", "Hi Kate")
        assert ok_res["telegram_message_id"] == 501
        assert len(mock_client.sent_calls) == 1

        # send_message_by_phone with allow_import_contacts=False blocks BEFORE ImportContactsRequest
        with pytest.raises(GatewayError, match="import_contacts_blocked_non_disposable"):
            await gw.send_message_by_phone(
                sess,
                "+14155550101",
                "Hi",
                allow_import_contacts=False,
            )
        assert mock_client.import_calls == 0

        # FakeGateway also enforces both guards & supports get_requirements_to_contact
        fgw = FakeGateway(
            contact_requirements={
                "@whale_stars": {"kind": "paid_stars", "stars_amount": 40},
                "@whale_prem": {"kind": "premium_only", "stars_amount": 0},
            },
            profiles={
                "some_channel": {"peer_type": "channel", "username": "some_channel"},
            },
        )
        reqs = await fgw.get_requirements_to_contact(sess, ["@whale_stars", "@whale_prem"])
        assert reqs["@whale_stars"] == {"kind": "paid_stars", "stars_amount": 40}
        assert reqs["@whale_prem"] == {"kind": "premium_only", "stars_amount": 0}

        with pytest.raises(GatewayError, match="blocked_non_private_chat"):
            await fgw.send_message(sess, "@some_channel", "Blocked")
        with pytest.raises(GatewayError, match="import_contacts_blocked_non_disposable"):
            await fgw.send_message_by_phone(sess, "+14155550101", "Blocked", allow_import_contacts=False)

    asyncio.run(_run())


def test_accounts_public_exposes_sim_geo_and_single_session_lease_blocks_dual_ip(db_conn) -> None:
    acc_id = _insert_account(
        db_conn,
        phone="+905321234567",
        session_path="data/sessions/acc34.session",
        proxy_url="socks5://user1:secretpass@1.2.3.4:1080",
    )
    row = as_dict(db_conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone())
    pub = _public(row)
    assert pub["sim_geo"] == "TR"
    assert _public({**row, "phone": "+79991234567"})["sim_geo"] == "CIS"
    assert _public({**row, "phone": "+88801234567"})["sim_geo"] == "FRAGMENT"

    t0 = 1_800_000_000.0
    # Owner A acquires lease on proxy IP 1.2.3.4
    ok_a, reason_a = acquire_single_session_lease(
        db_conn,
        acc_id,
        owner_id="vps-contabo:pid100",
        proxy_url="socks5://user1:secretpass@1.2.3.4:1080",
        ttl_seconds=120.0,
        now_epoch=t0,
    )
    assert ok_a is True
    assert reason_a == "lease_acquired"

    # Stored lease must never leak raw proxy password
    raw_kv = db_conn.execute(
        "SELECT value FROM kv_settings WHERE key = ?", (f"account_session_lease:{acc_id}",)
    ).fetchone()[0]
    assert "secretpass" not in raw_kv

    # Concurrent Owner B (e.g. local Mac) MUST be blocked
    ok_b, reason_b = acquire_single_session_lease(
        db_conn,
        acc_id,
        owner_id="mac-local:pid200",
        proxy_url="socks5://user1:secretpass@5.6.7.8:1080",
        ttl_seconds=120.0,
        now_epoch=t0 + 10.0,
    )
    assert ok_b is False
    assert "session_lease_conflict" in reason_b

    # Same Owner A switching to a DIFFERENT proxy IP while active lease exists MUST be blocked (#34 dual-IP guard)
    ok_dual, reason_dual = check_single_session_lease(
        db_conn,
        acc_id,
        owner_id="vps-contabo:pid100",
        proxy_url="socks5://user1:secretpass@9.9.9.9:1080",
        now_epoch=t0 + 15.0,
    )
    assert ok_dual is False
    assert reason_dual == "session_lease_dual_ip_conflict"

    # Same Owner A with SAME proxy IP can cleanly renew
    ok_renew, _ = acquire_single_session_lease(
        db_conn,
        acc_id,
        owner_id="vps-contabo:pid100",
        proxy_url="socks5://user1:secretpass@1.2.3.4:1080",
        ttl_seconds=120.0,
        now_epoch=t0 + 20.0,
    )
    assert ok_renew is True

    # Wrong owner cannot release Owner A's lease
    assert release_single_session_lease(db_conn, acc_id, owner_id="mac-local:pid200", now_epoch=t0 + 25.0) is False

    # Owner A releases -> Owner B can now safely acquire
    assert release_single_session_lease(db_conn, acc_id, owner_id="vps-contabo:pid100", now_epoch=t0 + 30.0) is True
    ok_b2, reason_b2 = acquire_single_session_lease(
        db_conn,
        acc_id,
        owner_id="mac-local:pid200",
        proxy_url="socks5://user1:secretpass@5.6.7.8:1080",
        ttl_seconds=60.0,
        now_epoch=t0 + 31.0,
    )
    assert ok_b2 is True
    assert reason_b2 == "lease_acquired"

    # After TTL expiry, another owner can acquire
    ok_exp, _ = acquire_single_session_lease(
        db_conn,
        acc_id,
        owner_id="vps-contabo:pid300",
        proxy_url="socks5://user1:secretpass@1.2.3.4:1080",
        ttl_seconds=120.0,
        now_epoch=t0 + 100.0,
    )
    assert ok_exp is True
