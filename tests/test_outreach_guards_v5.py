import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

_WORKTREE_ROOT = str(Path(__file__).resolve().parents[1])
if _WORKTREE_ROOT not in sys.path:
    sys.path.insert(0, _WORKTREE_ROOT)

from app.db import apply_canonical_vlad_outreach_v5, connect, init_db, utc_now
from app.leadgen_settings import (
    get_leadgen_config,
    push_discovered_now,
    resolve_target_b2b_tg_campaign_name,
    sync_leadgen_campaigns,
)
from app.mcp_server import handle_jsonrpc_message
from app.outreach import (
    create_campaign,
    get_campaign,
    import_campaign_csv,
    run_campaign_batch,
    update_campaign,
)
from app.telegram_gateway import GatewayError, TelegramGateway
from leadgen import crm_mcp_push, followup_agent, tg_curate, tg_enrich_leads
from leadgen.outreach_copy import (
    REVSHARE_OFFER_TEXT,
    SOFTUGC_PITCH_TEXT,
    VLAD_STEP2_TEMPLATE,
    VLAD_STEP3_TEXT,
)


class RecordingGateway(TelegramGateway):
    def __init__(
        self,
        *,
        broken_sessions: set[str] | None = None,
        live_messages_by_session_peer: dict[tuple[str, int], list[dict]] | None = None,
        on_after_send=None,
    ):
        self.sent: list[dict] = []
        self.broken_sessions = set(broken_sessions or set())
        self.live_messages_by_session_peer = dict(live_messages_by_session_peer or {})
        self.on_after_send = on_after_send

    async def request_code(self, phone: str, session_path: str) -> str:
        return "hash"

    async def confirm_code(self, phone: str, code: str, phone_code_hash: str, session_path: str) -> dict:
        return {"status": "connected"}

    async def confirm_password(self, password: str, session_path: str) -> dict:
        return {"status": "connected"}

    async def search_dialogs(self, session_path: str, query: str, limit: int = 30) -> list:
        if session_path in self.broken_sessions:
            raise GatewayError("The authorization key (session file) was used under two different IP addresses simultaneously")
        clean = (query or "").strip().lstrip("@").lower()
        fake_id = 100000 + (sum(ord(ch) for ch in clean) % 700000)
        return [{"telegram_user_id": fake_id, "username": clean, "name": clean.title()}]

    async def fetch_messages(self, session_path: str, peer_id: int, limit: int = 50) -> list:
        if session_path in self.broken_sessions:
            raise GatewayError("Session revoked / unauthorized")
        key = (session_path, int(peer_id))
        if key in self.live_messages_by_session_peer:
            return list(self.live_messages_by_session_peer[key])
        return []

    async def send_message(
        self,
        session_path: str,
        peer_id,
        text: str,
        reply_to: int | None = None,
        image_path=None,
    ) -> dict:
        if session_path in self.broken_sessions:
            raise GatewayError("The authorization key (session file) was used under two different IP addresses simultaneously")
        entry = {
            "session_path": session_path,
            "peer_id": peer_id,
            "text": text,
            "image_path": image_path,
        }
        self.sent.append(entry)
        if callable(self.on_after_send):
            self.on_after_send(entry)
        return {
            "telegram_message_id": 5000 + len(self.sent),
            "sent_at": utc_now(),
        }


def _seed_two_accounts(conn):
    now = utc_now()
    conn.executemany(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, health, telegram_name,
            daily_limit, sent_today, sent_date, created_at, updated_at
        ) VALUES (?, ?, ?, 'connected', 'active', ?, 20, 0, '2026-11-11', ?, ?)
        """,
        [
            (21, "+10000000021", "data/sessions/acc21.session", "Outreach Acc 21", now, now),
            (31, "+10000000031", "data/sessions/acc31.session", "Sergey Glebov", now, now),
        ],
    )
    conn.commit()


def _seed_prior_outgoing_msg(
    conn,
    *,
    account_id: int,
    peer_id: int,
    username: str,
    text: str = "Hey,\n\nInitial SoftUGC touch.",
    sent_at: str = "2026-09-14T10:00:00",
) -> int:
    cur = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title,
            last_message_at, last_message_preview, created_at, updated_at
        ) VALUES (?, 'user', ?, ?, ?, ?, ?, ?, ?)
        """,
        (account_id, peer_id, username, username, sent_at, text[:80], sent_at, sent_at),
    )
    dlg_id = int(cur.lastrowid)
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (?, 101, 'out', ?, ?, ?, ?)
        """,
        (dlg_id, text, sent_at, sent_at, sent_at),
    )
    conn.commit()
    return dlg_id


# ---------------------------------------------------------------------------
# 1) Pinning sent_account_id & Iron Invariant blocking follow-up in empty chat
# ---------------------------------------------------------------------------
def test_v5_guard1_followup_never_switches_account_and_blocks_empty_chat(tmp_path):
    conn = connect(tmp_path / "guard1.db")
    init_db(conn)
    _seed_two_accounts(conn)

    camp = create_campaign(
        conn,
        name="SoftUGC — База Все2",
        account_ids=[21, 31],
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
            {"step_order": 2, "delay_hours": 24, "template_text": VLAD_STEP2_TEMPLATE},
            {"step_order": 3, "delay_hours": 72, "template_text": VLAD_STEP3_TEXT},
        ],
    )
    now = "2026-11-11T10:00:00"

    # Case A: Step 0 pins sent_account_id immediately and marks cloud_persistence_dirty_at
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, current_step, status, created_at, updated_at
        ) VALUES (?, 200001, 'freshfounder', 'Fresh', 'FreshAI', 'SaaS', ?, 0, 'pending', ?, ?)
        """,
        (
            camp["id"],
            f"Hey,\n\nSaw FreshAI. Steady signups are tough.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}",
            now,
            now,
        ),
    )
    conn.commit()

    gw_step0 = RecordingGateway()
    res0 = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw_step0, max_send=1))
    assert res0["sent"] == 1
    fresh_row = conn.execute(
        "SELECT status, current_step, sent_account_id, assigned_account_id FROM campaign_recipients WHERE username = 'freshfounder'"
    ).fetchone()
    assert fresh_row["status"] == "in_progress"
    assert fresh_row["current_step"] == 1
    assert fresh_row["sent_account_id"] == 21
    assert fresh_row["assigned_account_id"] == 21
    dirty_kv = conn.execute(
        "SELECT value FROM kv_settings WHERE key = 'cloud_persistence_dirty_at'"
    ).fetchone()
    assert dirty_kv is not None and dirty_kv["value"]

    # Case B: Joseph Chang (@joseph0201) got Step 1 on 2026-09-14 from account 21 (sent_account_id NULL historically),
    # and now account 21 hits its daily limit (sent_today=20) while account 31 (Sergey Glebov) is wide open!
    # Account 31 has an EMPTY chat with Joseph Chang -> MUST NOT send Step 2 from account 31; must keep in_progress!
    _seed_prior_outgoing_msg(
        conn,
        account_id=21,
        peer_id=300201,
        username="joseph0201",
        text="Hey,\n\nSaw OpenFi.",
        sent_at="2026-09-14T12:00:00",
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            sent_account_id, assigned_account_id, current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (?, 300201, 'joseph0201', 'Joseph Chang', 'OpenFi', 'Финтех', NULL, NULL, 1, 'in_progress', '2026-09-14T12:00:00', ?, ?)
        """,
        (camp["id"], now, now),
    )
    today_str = conn.execute("SELECT sent_date FROM accounts WHERE id = 21").fetchone()[0]
    from app.db import utc_today

    conn.execute(
        "UPDATE accounts SET sent_today = 20, daily_limit = 20, sent_date = ? WHERE id = 21",
        (utc_today(),),
    )
    # Case C: Jeremy | OpenEden (@jeremy_openeden) is at current_step=1 in DB, but has ZERO outgoing messages in `messages`!
    # Follow-up MUST be blocked and moved to status='completed' with exact error reason!
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            sent_account_id, assigned_account_id, current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (?, 300999, 'jeremy_openeden', 'Jeremy | OpenEden', 'OpenEden', 'DeFi', 31, 31, 1, 'in_progress', '2026-10-01T12:00:00', ?, ?)
        """,
        (camp["id"], now, now),
    )
    conn.commit()

    gw_followup = RecordingGateway(
        live_messages_by_session_peer={
            ("data/sessions/acc21.session", 300201): [
                {"telegram_message_id": 101, "direction": "out", "text": "Hey,\n\nSaw OpenFi.", "sent_at": "2026-09-14T12:00:00"}
            ]
        }
    )
    res_fu = asyncio.run(
        run_campaign_batch(conn, camp["id"], gateway=gw_followup, max_send=10, respect_delays=True)
    )
    assert res_fu["sent"] == 0
    assert gw_followup.sent == []

    joseph = conn.execute(
        "SELECT status, current_step, sent_account_id, error_text FROM campaign_recipients WHERE username = 'joseph0201'"
    ).fetchone()
    # Historical sent_account_id=21 was resolved & saved, and because acc 21 is at limit, Joseph stays in_progress (NOT sent via acc 31!)
    assert joseph["sent_account_id"] == 21
    assert joseph["status"] == "in_progress"
    assert joseph["current_step"] == 1

    jeremy = conn.execute(
        "SELECT status, current_step, error_text FROM campaign_recipients WHERE username = 'jeremy_openeden'"
    ).fetchone()
    assert jeremy["status"] == "completed"
    assert jeremy["error_text"] == "Фоллоу-ап заблокирован: нет предыдущего сообщения в чате"

    # Also test: if account 21 has quota, ONLY account 21 sends Step 2 to Joseph; if account 21 session fails mid-batch, it STILL never rotates to account 31!
    conn.execute("UPDATE accounts SET sent_today = 0 WHERE id = 21")
    conn.commit()
    gw_broken_21 = RecordingGateway(broken_sessions={"data/sessions/acc21.session"})
    res_broken = asyncio.run(
        run_campaign_batch(conn, camp["id"], gateway=gw_broken_21, max_send=10, respect_delays=True)
    )
    assert res_broken["sent"] == 0
    assert gw_broken_21.sent == []
    joseph_after_err = conn.execute(
        "SELECT status, current_step, sent_account_id, error_text FROM campaign_recipients WHERE username = 'joseph0201'"
    ).fetchone()
    assert joseph_after_err["status"] == "completed"
    assert joseph_after_err["current_step"] == 1
    assert joseph_after_err["sent_account_id"] == 21
    assert joseph_after_err["error_text"] == "Цепочка остановлена: исходный аккаунт деавторизован (unauthorized)"


# ---------------------------------------------------------------------------
# 2) Anti-Duplicate Send Guard on Step 0 (cross-campaign, intra-campaign, messages)
# ---------------------------------------------------------------------------
def test_v5_guard2_anti_duplicate_step0_across_campaigns_within_campaign_and_messages(tmp_path):
    conn = connect(tmp_path / "guard2.db")
    init_db(conn)
    _seed_two_accounts(conn)

    old_camp = create_campaign(
        conn,
        name="Leadgen Auto (TG)",
        account_ids=[21],
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    new_camp = create_campaign(
        conn,
        name="SoftUGC — База Все2",
        account_ids=[21, 31],
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
            {"step_order": 2, "delay_hours": 24, "template_text": VLAD_STEP2_TEMPLATE},
        ],
    )
    now = "2026-11-11T10:00:00"
    canonical_blur_text = (
        f"Hey,\n\nSaw HigherLevel. Consistent user growth is hard.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )

    # 1) Cross-campaign duplicate: @higherlevel already contacted in old_camp (status='completed', current_step=1)
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (?, 401001, 'higherlevel', 'Blur', 'HigherLevel', ?, 1, 'completed', '2026-11-10T19:51:00', ?, ?)
        """,
        (old_camp["id"], canonical_blur_text, now, now),
    )
    # Duplicate row in new_camp with '@HigherLevel' casing
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, created_at, updated_at
        ) VALUES (?, 401001, '@HigherLevel', 'Blur', 'HigherLevel', ?, 0, 'pending', ?, ?)
        """,
        (new_camp["id"], canonical_blur_text, now, now),
    )

    # 2) Intra-campaign duplicate in same batch: two pending rows for 'samebatch_founder'
    batch_pitch = (
        f"Hey,\n\nSaw NovaPay. Paid ads get pricey.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, created_at, updated_at
        ) VALUES (?, ?, ?, 'Nova', 'NovaPay', ?, 0, 'pending', ?, ?)
        """,
        [
            (new_camp["id"], 402001, "samebatch_founder", batch_pitch, now, now),
            (new_camp["id"], 402002, "@SameBatch_Founder", batch_pitch, now, now),
        ],
    )

    # 3) Crash-before-checkpoint duplicate in `messages`: outgoing message with identical stripped text already in `messages`!
    crash_pitch = (
        f"Hey,\n\nSaw CrashSafe. Scaling organically takes volume.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )
    _seed_prior_outgoing_msg(
        conn,
        account_id=31,
        peer_id=403001,
        username="crash_dup_user",
        text=f"  {crash_pitch}\n ",
        sent_at="2026-11-11T09:30:00",
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, created_at, updated_at
        ) VALUES (?, 403001, 'crash_dup_user', 'CrashUser', 'CrashSafe', ?, 0, 'pending', ?, ?)
        """,
        (new_camp["id"], crash_pitch, now, now),
    )
    conn.commit()

    gw = RecordingGateway()
    res = asyncio.run(run_campaign_batch(conn, new_camp["id"], gateway=gw, max_send=10))
    # ONLY the first 'samebatch_founder' row should actually be sent!
    assert res["sent"] == 1
    assert len(gw.sent) == 1
    assert "NovaPay" in gw.sent[0]["text"]

    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT id, username, status, current_step, sent_account_id, error_text FROM campaign_recipients WHERE campaign_id = ? ORDER BY id ASC",
            (new_camp["id"],),
        ).fetchall()
    ]
    # Row 0: @HigherLevel -> skipped cross-campaign duplicate
    assert rows[0]["status"] == "completed"
    assert rows[0]["current_step"] == 0
    assert rows[0]["error_text"] == "Пропущен дубль: контакт уже получал аутрич"
    # Row 1: first samebatch_founder -> sent Step 0
    assert rows[1]["status"] == "in_progress"
    assert rows[1]["current_step"] == 1
    assert rows[1]["sent_account_id"] in (21, 31)
    # Row 2: second @SameBatch_Founder -> skipped intra-campaign duplicate
    assert rows[2]["status"] == "completed"
    assert rows[2]["current_step"] == 0
    assert rows[2]["error_text"] == "Пропущен дубль: контакт уже получал аутрич"
    # Row 3: crash_dup_user -> synced from `messages` without resending!
    assert rows[3]["status"] == "in_progress"
    assert rows[3]["current_step"] == 1
    assert rows[3]["sent_account_id"] == 31
    assert rows[3]["error_text"] is None


# ---------------------------------------------------------------------------
# 3) On-the-fly auto-upgrade of CreatorOS / ceiling / plug-and-play growth arm
# ---------------------------------------------------------------------------
def test_v5_guard3_auto_upgrades_creatoros_and_ceiling_on_the_fly_and_scrubs_followup_agent(tmp_path):
    conn = connect(tmp_path / "guard3.db")
    init_db(conn)
    _seed_two_accounts(conn)

    b2b_camp = create_campaign(
        conn,
        name="SoftUGC — База Все2",
        account_ids=[21],
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    vac_camp = create_campaign(
        conn,
        name="TG Вакансии",
        account_ids=[31],
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    now = utc_now()

    # Insert raw legacy texts directly into SQLite (simulating uncleaned DB rows)
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, current_step, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'SaaS', ?, 0, 'pending', ?, ?)
        """,
        [
            (
                b2b_camp["id"],
                501001,
                "legacy_ceiling",
                "Alex",
                "LoopMetrics",
                "If your user growth has hit a ceiling, it's usually not the product - it's the cost of reach. Saw LoopMetrics. Want to see how it's set up for a",
                now,
                now,
            ),
            (
                b2b_camp["id"],
                501002,
                "legacy_creatoros",
                "Sam",
                "ChainPulse",
                "Hey Sam, we built CreatorOS as a plug-and-play growth arm for Web3 apps. Open to a quick chat?",
                now,
                now,
            ),
            (
                vac_camp["id"],
                501003,
                "hr_vacancy_lead",
                "HR Anna",
                "SMM Studio",
                "Привет! Откликаюсь на вакансию рилсмейкера, вот портфолио.",
                now,
                now,
            ),
        ],
    )
    conn.commit()

    gw = RecordingGateway()
    res_b2b = asyncio.run(run_campaign_batch(conn, b2b_camp["id"], gateway=gw, max_send=10))
    assert res_b2b["sent"] == 2
    for sent_msg in gw.sent:
        txt = sent_msg["text"]
        assert "creatoros" not in txt.lower()
        assert "if your user growth has hit a ceiling" not in txt.lower()
        assert "plug-and-play growth arm" not in txt.lower()
        assert "SoftUGC" in txt
        assert txt.endswith(REVSHARE_OFFER_TEXT)

    gw_vac = RecordingGateway()
    res_vac = asyncio.run(run_campaign_batch(conn, vac_camp["id"], gateway=gw_vac, max_send=5))
    assert res_vac["sent"] == 1
    assert gw_vac.sent[0]["text"] == "Привет! Откликаюсь на вакансию рилсмейкера, вот портфолио."

    # Verify followup_agent has zero CreatorOS leaks and cannot send outside CRM
    sanitized_fu = followup_agent._sanitize_followup("Checking in from CreatorOS on your reels")
    assert "creatoros" not in sanitized_fu.lower()
    problems = followup_agent.validate_followup_pair("Ping from CreatorOS?", "Second ping?")
    assert "f1_repeats_case_or_brand" in problems
    fu_src = Path(followup_agent.__file__).read_text(encoding="utf-8")
    assert "TelegramClient" not in fu_src
    assert "send_message(" not in fu_src


# ---------------------------------------------------------------------------
# 4) Migration apply_canonical_vlad_outreach_v5
# ---------------------------------------------------------------------------
def test_v5_guard4_migration_freezes_old_in_progress_consolidates_vse2_and_preserves_vacancies(tmp_path):
    conn = connect(tmp_path / "guard4.db")
    init_db(conn)
    _seed_two_accounts(conn)

    camp_auto = create_campaign(
        conn,
        name="Leadgen Auto (TG)",
        account_ids=[21],
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    camp_vse2 = create_campaign(
        conn,
        name="SoftUGC — База Все2 (2 лида)",
        account_ids=[21, 31],
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    camp_vac = create_campaign(
        conn,
        name="TG Вакансии",
        account_ids=[21],
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
            {"step_order": 2, "delay_hours": 24, "template_text": "Фоллоу-ап по вакансии"},
        ],
    )
    # Put both B2B campaigns in running/leadgen_enabled=1 before migration to verify migration pauses & disables both
    conn.execute(
        "UPDATE campaigns SET status = 'running', leadgen_enabled = 1 WHERE id IN (?, ?)",
        (camp_auto["id"], camp_vse2["id"]),
    )
    now = "2026-11-11T10:00:00"

    # Seed historical outgoing message for mantegna on account 21
    _seed_prior_outgoing_msg(
        conn,
        account_id=21,
        peer_id=600101,
        username="mantegna",
        text="Old step 1 to mantegna",
        sent_at="2026-11-10T15:00:00",
    )

    # Seed recipients in SoftUGC — База Все2 (#5):
    # - mantegna & vaibhavsharda at current_step=1, status='in_progress' (MUST be closed to 'completed' + sent_account_id backfilled)
    # - existing_clean at current_step=0, status='pending'
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, extra_json, current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'SaaS', ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                camp_vse2["id"],
                600101,
                "mantegna",
                "Mantegna",
                "Mantegna Labs",
                "Old step 1",
                json.dumps({"fine_status": "need_step2"}),
                1,
                "in_progress",
                "2026-11-10T15:00:00",
                now,
                now,
            ),
            (
                camp_vse2["id"],
                600102,
                "vaibhavsharda",
                "Vaibhav",
                "Fabric",
                "Old step 1",
                None,
                2,
                "in_progress",
                "2026-11-10T16:00:00",
                now,
                now,
            ),
            (
                camp_vse2["id"],
                600103,
                "existing_clean",
                "Clean",
                "CleanSaaS",
                f"Hey,\n\nSaw CleanSaaS.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}",
                None,
                0,
                "pending",
                None,
                now,
                now,
            ),
        ],
    )

    # Seed recipients in Leadgen Auto (TG) (#4):
    # - clean_from_auto (step=0, pending -> MUST move to #5)
    # - existing_clean duplicate (@Existing_Clean, step=0, pending -> MUST be deleted from #4)
    # - offline_pool_ru (offline RU non-ICP -> MUST NOT move to #5)
    # - old_auto_inprog (step=1, in_progress -> MUST close to 'completed')
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, website, category, their_angle,
            step1_text, current_step, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                camp_auto["id"],
                600201,
                "@clean_from_auto",
                "Founder",
                "OrbitAI",
                "https://orbitai.io",
                "AI",
                "AI workflow automation tool",
                "Old CreatorOS draft",
                0,
                "pending",
                now,
                now,
            ),
            (
                camp_auto["id"],
                600202,
                "@Existing_Clean",
                "Clean Dup",
                "CleanSaaS",
                "",
                "SaaS",
                "SaaS app",
                "Dup draft",
                0,
                "pending",
                now,
                now,
            ),
            (
                camp_auto["id"],
                600203,
                "pool_builder_ru",
                "Бассейны РФ",
                "Simple Pools",
                "simple-pools.ru",
                "Строительство",
                "Строительство бассейнов под ключ",
                "Привет",
                0,
                "pending",
                now,
                now,
            ),
            (
                camp_auto["id"],
                600204,
                "old_auto_inprog",
                "OldAuto",
                "OldCo",
                "",
                "SaaS",
                "SaaS",
                "Step 1 sent",
                1,
                "in_progress",
                now,
                now,
            ),
        ],
    )

    # Seed active in_progress recipient in TG Вакансии (Cyrillic 'Вакансии' -> MUST remain untouched!)
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company,
            step1_text, current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (?, 600301, 'vacancy_hr_active', 'HR', 'Agency', 'Отклик', 1, 'in_progress', '2026-11-10T18:00:00', ?, ?)
        """,
        (camp_vac["id"], now, now),
    )
    # Remove v5 kv marker seeded by empty init_db so we run migration against populated data
    conn.execute("DELETE FROM kv_settings WHERE key = 'canonical_vlad_outreach_v5'")
    conn.commit()

    stats = apply_canonical_vlad_outreach_v5(conn)
    assert stats["already_applied"] is False
    assert stats["closed_in_progress"] == 3  # mantegna, vaibhavsharda, old_auto_inprog
    assert stats["backfilled_sent_account"] == 1  # mantegna -> 21
    assert stats["moved_to_vse2"] == 1  # clean_from_auto
    assert stats["dedup_deleted_from_auto"] == 1  # @Existing_Clean

    # Repeat call must be idempotent
    stats_again = apply_canonical_vlad_outreach_v5(conn)
    assert stats_again["already_applied"] is True

    # Verify mantegna & vaibhavsharda are completed and mantegna has sent_account_id=21 + fine_status='completed'
    mantegna = conn.execute(
        "SELECT status, sent_account_id, extra_json FROM campaign_recipients WHERE username = 'mantegna'"
    ).fetchone()
    assert mantegna["status"] == "completed"
    assert mantegna["sent_account_id"] == 21
    assert json.loads(mantegna["extra_json"])["fine_status"] == "completed"

    vaibhav = conn.execute(
        "SELECT status FROM campaign_recipients WHERE username = 'vaibhavsharda'"
    ).fetchone()
    assert vaibhav["status"] == "completed"

    # Verify clean_from_auto moved to camp_vse2 with upgraded canonical SoftUGC step1_text
    moved = conn.execute(
        "SELECT campaign_id, status, current_step, step1_text FROM campaign_recipients WHERE username = 'clean_from_auto'"
    ).fetchone()
    assert moved["campaign_id"] == camp_vse2["id"]
    assert moved["status"] == "pending"
    assert moved["current_step"] == 0
    assert "SoftUGC" in moved["step1_text"]
    assert moved["step1_text"].endswith(REVSHARE_OFFER_TEXT)

    # Duplicate @Existing_Clean was deleted from camp_auto
    dup_count = conn.execute(
        "SELECT COUNT(*) FROM campaign_recipients WHERE lower(username) = 'existing_clean'"
    ).fetchone()[0]
    assert dup_count == 1

    # Both B2B campaigns are paused and leadgen_enabled = 0
    for cid in (camp_auto["id"], camp_vse2["id"]):
        crow = conn.execute("SELECT status, leadgen_enabled FROM campaigns WHERE id = ?", (cid,)).fetchone()
        assert crow["status"] == "paused"
        assert int(crow["leadgen_enabled"]) == 0

    # TG Вакансии in_progress row was NOT touched!
    vac_rec = conn.execute(
        "SELECT status, current_step FROM campaign_recipients WHERE username = 'vacancy_hr_active'"
    ).fetchone()
    assert vac_rec["status"] == "in_progress"
    assert vac_rec["current_step"] == 1


# ---------------------------------------------------------------------------
# 5) Auto-routing of new B2B leads to SoftUGC — База Все2 & claude-sonnet-5
# ---------------------------------------------------------------------------
def test_v5_guard5_mcp_and_leadgen_route_b2b_to_softugc_vse2_vacancies_separate_and_sonnet5(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "guard5.db"
    conn = connect(db_path)
    init_db(conn)
    _seed_two_accounts(conn)

    # Clean DB fallback (when legacy Все2 is unlinked): routes to 'Whales EN — TG'
    assert resolve_target_b2b_tg_campaign_name(conn, "") == "Whales EN — TG"

    # Create SoftUGC — База Все2 (paused, leadgen_enabled=0) and Leadgen Auto (TG)
    camp_auto = create_campaign(
        conn,
        name="Leadgen Auto (TG)",
        account_ids=[21],
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    camp_vse2 = create_campaign(
        conn,
        name="SoftUGC — База Все2 (10 лидов)",
        account_ids=[21, 31],
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    update_campaign(conn, camp_vse2["id"], status="paused", leadgen_enabled=False)
    conn.close()

    # Track calls to generate_vlad_sonnet_batch(..., model="claude-sonnet-5")
    sonnet_calls: list[dict] = []

    def _fake_sonnet_batch(leads, *, api_key=None, base_url=None, model="claude-sonnet-5", timeout=90):
        sonnet_calls.append({"count": len(leads), "model": model, "leads": list(leads)})
        out = []
        for ld in leads:
            comp = ld.get("company") or ld.get("name") or "Product"
            out.append(
                {
                    "audience": (
                        "players"
                        if any(k in str(ld.get("category") or "").lower() for k in ("game", "gaming"))
                        else "users"
                    ),
                    "step1_text": (
                        f"Hey,\n\nSaw {comp}. Custom Sonnet pain paragraph for {comp}.\n\n"
                        f"{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
                    ),
                }
            )
        return out

    monkeypatch.setenv("RELAYFAST_API_KEY", "test-relayfast-key")
    monkeypatch.setenv("CRMTG_AUTO_SONNET", "1")
    monkeypatch.setattr("leadgen.outreach_copy.generate_vlad_sonnet_batch", _fake_sonnet_batch)
    monkeypatch.setattr(crm_mcp_push, "generate_vlad_sonnet_batch", _fake_sonnet_batch)

    # A) MCP ingest_discovered_leads with mixed B2B + Vacancy items and default campaign_name
    rpc_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "ingest_discovered_leads",
            "arguments": {
                "campaign_name": "Leadgen Auto (TG)",
                "activate_campaign": False,
                "leads": [
                    {
                        "username": "@pixelquest_founder",
                        "name": "PixelQuest",
                        "company": "PixelQuest",
                        "category": "Gaming",
                        "their_angle": "Multiplayer browser RPG",
                        "source": "yc_ph",
                    },
                    {
                        "username": "@hr_reels_job",
                        "name": "Ищем рилсмейкера",
                        "company": "BrandStudio",
                        "category": "Вакансия",
                        "source": "tg_jobs",
                        "step1_text": "Привет! Пишу по вакансии рилсмейкера.",
                    },
                ],
            },
        },
    }
    conn = connect(db_path)
    resp = handle_jsonrpc_message(conn, rpc_req)
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["enrolled_in_campaign"] == 2
    # Whale/B2B lead landed in Whales EN — TG, NOT in Leadgen Auto (TG) or legacy SoftUGC — База Все2!
    whales_camp = conn.execute(
        "SELECT id FROM campaigns WHERE name = 'Whales EN — TG'"
    ).fetchone()
    assert whales_camp is not None
    whales_camp_id = int(whales_camp["id"])
    vse2_rec = conn.execute(
        "SELECT campaign_id, step1_text, step2_text, step3_text, extra_json FROM campaign_recipients WHERE username = 'pixelquest_founder'"
    ).fetchone()
    assert vse2_rec is not None
    assert vse2_rec["campaign_id"] == whales_camp_id
    assert vse2_rec["campaign_id"] != camp_vse2["id"]
    assert vse2_rec["campaign_id"] != camp_auto["id"]
    assert "PixelQuest" in vse2_rec["step1_text"]
    assert "Want to see 3 demo reels for PixelQuest?" in vse2_rec["step1_text"]
    assert REVSHARE_OFFER_TEXT not in vse2_rec["step1_text"]
    assert "(which equals highly qualified players)" in vse2_rec["step2_text"]
    assert vse2_rec["step3_text"] == VLAD_STEP3_TEXT
    assert json.loads(vse2_rec["extra_json"])["audience"] == "players"

    # Vacancy lead landed in 'Client Reels & Вакансии RU — TG', NOT in SoftUGC — База Все2!
    vac_rec = conn.execute(
        """
        SELECT cr.step1_text, c.name AS camp_name
        FROM campaign_recipients cr
        JOIN campaigns c ON c.id = cr.campaign_id
        WHERE cr.username = 'hr_reels_job'
        """
    ).fetchone()
    assert vac_rec is not None
    assert vac_rec["camp_name"] == "Client Reels & Вакансии RU — TG"
    assert vac_rec["step1_text"] == "Привет! Пишу по вакансии рилсмейкера."

    # SoftUGC — База Все2 stayed paused with leadgen_enabled=0 even after get_leadgen_config / sync_leadgen_campaigns
    cfg = get_leadgen_config(conn)
    assert cfg["b2b"]["target_campaign_tg"] == "Whales EN — TG"
    sync_leadgen_campaigns(conn, cfg)
    vse2_camp_row = conn.execute(
        "SELECT status, leadgen_enabled FROM campaigns WHERE id = ?", (camp_vse2["id"],)
    ).fetchone()
    assert vse2_camp_row["status"] == "paused"
    assert int(vse2_camp_row["leadgen_enabled"]) == 0
    conn.close()

    # B) crm_mcp_push direct DB mode also routes default 'Leadgen Autopilot' to Whales EN — TG + claude-sonnet-5
    push_items = [
        {
            "username": "directpush_saas",
            "name": "FlowDesk",
            "company": "FlowDesk",
            "category": "SaaS",
            "their_angle": "AI support desk for startups",
            "source": "tg_ad_spy",
        }
    ]
    crm_mcp_push._apply_sonnet_batch_to_records(push_items)
    push_res = crm_mcp_push.push_leads_via_mcp(
        push_items,
        campaign_name="Leadgen Autopilot",
        db_path=str(db_path),
    )
    assert push_res["campaign_id"] == whales_camp_id
    assert "Custom Sonnet pain paragraph for FlowDesk" in push_items[0]["step1_text"]

    # C) tg_enrich_leads and tg_curate also invoke claude-sonnet-5 and populate followup_1 / followup_2
    enrich_rows = [{"username": "enrich_ai", "project": "SynthVoice", "category": "AI", "what_they_do": "Voice AI SaaS"}]
    tg_enrich_leads.apply_vlad_sonnet_or_fallback(enrich_rows)
    assert "Custom Sonnet pain paragraph for SynthVoice" in enrich_rows[0]["first_touch"]
    assert enrich_rows[0]["followup_2"] == VLAD_STEP3_TEXT

    curate_rows = [{"username": "curate_ai", "project": "ClipRadar", "category": "SaaS", "what_they_do": "Analytics tool"}]
    curated = tg_curate.curate_rows(curate_rows)
    assert "Custom Sonnet pain paragraph for ClipRadar" in curated[0]["first_touch"]
    assert curated[0]["followup_2"] == VLAD_STEP3_TEXT

    assert len(sonnet_calls) >= 3
    assert all(c["model"] == "claude-sonnet-5" for c in sonnet_calls)


def test_qa_ring_campaign_self_send_guard_and_2h_delays(tmp_path, monkeypatch):
    conn = connect(tmp_path / "qa_ring.db")
    init_db(conn)
    now_holder = {"val": "2026-11-11T12:00:00"}
    import sys
    import app.outreach as outreach_mod

    monkeypatch.setattr(outreach_mod, "utc_now", lambda: now_holder["val"])
    monkeypatch.setattr(sys.modules[__name__], "utc_now", lambda: now_holder["val"])

    ring_accounts = [
        (21, "tim_cros", 5680938518),
        (30, "subscale", 6181048768),
        (27, "vladwilhelm", 978069541),
        (31, "make1tlo", 6805655381),
    ]
    for aid, uname, tid in ring_accounts:
        conn.execute(
            """
            INSERT INTO accounts (
                id, phone, session_path, status, telegram_user_id, telegram_username,
                telegram_name, created_at, health, updated_at, daily_limit, sent_today, provider
            ) VALUES (?, ?, ?, 'connected', ?, ?, ?, ?, 'active', ?, 20, 0, 'telegram')
            """,
            (aid, f"+1000000{aid}", f"data/sessions/acc{aid}.session", tid, uname, uname, now_holder["val"], now_holder["val"]),
        )

    # Seed old completed row for make1tlo in B2B campaign #5 — QA campaign must NOT be blocked by it
    b2b_camp = create_campaign(
        conn,
        name="SoftUGC — База Все2",
        account_ids=[21, 30, 27, 31],
        status="paused",
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, created_at, updated_at
        ) VALUES (?, 6805655381, 'make1tlo', 'Sergey', 'SoftUGC', 'old pitch', 3, 'completed', ?, ?)
        """,
        (b2b_camp["id"], now_holder["val"], now_holder["val"]),
    )

    qa_camp = create_campaign(
        conn,
        name="[QA ТЕСТ] SoftUGC — Свои аккаунты (интервал 2ч)",
        account_ids=[21, 30, 27, 31],
        daily_limit=50,
        status="running",
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
            {"step_order": 2, "delay_hours": 2, "template_text": VLAD_STEP2_TEMPLATE},
            {
                "step_order": 3,
                "delay_hours": 2,
                "template_text": VLAD_STEP3_TEXT,
                "image_url": "/media/outreach/4fa85f083f9e2911.jpg",
            },
        ],
    )

    # Deliberately set assigned_account_id=21 on recipient tim_cros (id=21) to prove self-send guard rotates to non-self!
    for idx, (aid, uname, tid) in enumerate(ring_accounts):
        sender_id = 21 if aid == 21 else ring_accounts[(idx - 1) % len(ring_accounts)][0]
        pitch = f"Hey,\n\nSaw {uname} Studio.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, assigned_account_id, telegram_user_id, username, name, company,
                category, step1_text, current_step, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'SaaS', ?, 0, 'pending', ?, ?)
            """,
            (qa_camp["id"], sender_id, tid, uname, uname, f"{uname} Studio", pitch, now_holder["val"], now_holder["val"]),
        )
    conn.commit()

    def _record_live(entry: dict) -> None:
        pid = entry["peer_id"]
        if isinstance(pid, int):
            gw.live_messages_by_session_peer.setdefault((entry["session_path"], pid), []).append(
                {
                    "telegram_message_id": len(gw.sent) + 100,
                    "direction": "out",
                    "text": entry["text"],
                    "sent_at": now_holder["val"],
                }
            )

    gw = RecordingGateway(on_after_send=_record_live)
    # T+0h: Step 1 sends to all 4, and tim_cros NEVER receives from itself (acc21)!
    res1 = asyncio.run(run_campaign_batch(conn, qa_camp["id"], gateway=gw, max_send=10, respect_delays=True))
    assert res1["sent"] == 4
    for s in gw.sent:
        peer_val = s.get("peer_id") or s.get("peer")
        if peer_val == 5680938518 or peer_val == "@tim_cros":
            assert s.get("session_path", s.get("session")) != "data/sessions/acc21.session"

    pinned_by_uname = {
        r["username"]: int(r["sent_account_id"])
        for r in conn.execute(
            "SELECT username, sent_account_id FROM campaign_recipients WHERE campaign_id = ?",
            (qa_camp["id"],),
        ).fetchall()
    }
    assert pinned_by_uname["tim_cros"] != 21

    # T+1h30m (< 2 hours): 0 follow-ups sent!
    now_holder["val"] = "2026-11-11T13:30:00"
    prev_len = len(gw.sent)
    res_early = asyncio.run(run_campaign_batch(conn, qa_camp["id"], gateway=gw, max_send=10, respect_delays=True))
    assert res_early["sent"] == 0
    assert len(gw.sent) == prev_len

    # T+2h05m: Step 2 sends strictly from each recipient's pinned sent_account_id!
    now_holder["val"] = "2026-11-11T14:05:00"
    prev_len = len(gw.sent)
    res2 = asyncio.run(run_campaign_batch(conn, qa_camp["id"], gateway=gw, max_send=10, respect_delays=True))
    assert res2["sent"] == 4
    for s in gw.sent[prev_len:]:
        assert "500K-2M reach" in s["text"]

    # T+4h10m: Step 3 sends Kermit + 'You’re doing me dirty mate... :(((' strictly from pinned sent_account_id!
    now_holder["val"] = "2026-11-11T16:10:00"
    prev_len = len(gw.sent)
    res3 = asyncio.run(run_campaign_batch(conn, qa_camp["id"], gateway=gw, max_send=10, respect_delays=True))
    assert res3["sent"] == 4
    for s in gw.sent[prev_len:]:
        assert s["text"] == VLAD_STEP3_TEXT
        assert s["image_path"] == "/media/outreach/4fa85f083f9e2911.jpg"

    # B2B campaign #5 remained paused with 0 sends!
    c5_state = conn.execute("SELECT status FROM campaigns WHERE id = ?", (b2b_camp["id"],)).fetchone()
    assert c5_state["status"] == "paused"


# ---------------------------------------------------------------------------
# 8) @SpamBot /start self-healing & campaign cleanup
# ---------------------------------------------------------------------------
def test_spambot_auto_start_clears_expired_limit_and_retries_immediately(tmp_path):
    conn = connect(tmp_path / "spambot_clear.db")
    init_db(conn)
    _seed_two_accounts(conn)

    camp = create_campaign(
        conn,
        name="[QA] SpamBot Clear Retry",
        account_ids=[21],
        status="running",
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    now = "2026-11-11T17:20:00"
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, current_step, status, created_at, updated_at
        ) VALUES (?, 88001, 'fresh_founder', 'Fresh', 'FreshAI', 'AI', 'Hey — quick check', 0, 'pending', ?, ?)
        """,
        (camp["id"], now, now),
    )
    conn.commit()

    class _SoftLimitedGateway:
        def __init__(self):
            self.spambot_started = False
            self.send_attempts = 0

        async def search_dialogs(self, session_path, query, limit=1):
            return [{"telegram_user_id": 88001, "username": "fresh_founder"}]

        async def probe_spambot(self, session_path):
            self.spambot_started = True
            return {
                "ok": True,
                "limited": False,
                "reply_text": "Good news, no limits are currently applied to your account. You’re free as a bird!",
            }

        async def send_message(self, session_path, peer_id, text, reply_to=None, image_path=None):
            self.send_attempts += 1
            if not self.spambot_started:
                raise RuntimeError(
                    "The account is limited (spam-reported) and cannot message non-contacts. Check @SpamBot"
                )
            return {"telegram_message_id": 7001, "sent_at": now}

    gw = _SoftLimitedGateway()
    res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=5))
    assert gw.spambot_started is True
    assert gw.send_attempts == 2
    assert res["sent"] == 1
    acc = conn.execute("SELECT health, last_error FROM accounts WHERE id = 21").fetchone()
    assert acc["health"] == "active"
    assert acc["last_error"] is None
    from app.telegram_gateway import _parse_spambot_reply
    assert _parse_spambot_reply("Ваш аккаунт свободен от каких-либо ограничений.") is False


def test_spambot_auto_start_distinguishes_regional_peerflood_from_account_freeze(tmp_path):
    conn = connect(tmp_path / "spambot_geo.db")
    init_db(conn)
    _seed_two_accounts(conn)

    camp = create_campaign(
        conn,
        name="[QA] SpamBot Regional PeerFlood",
        account_ids=[21, 31],
        status="running",
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    now = "2026-11-11T17:25:00"
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, assigned_account_id, current_step, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'GeoCo', 'SaaS', 'Hey — geo check', 21, 0, 'pending', ?, ?)
        """,
        [
            (camp["id"], 99001, "cis_target", "CIS Target", now, now),
            (camp["id"], 99002, "us_target", "US Target", now, now),
        ],
    )
    conn.commit()

    class _RegionalPeerFloodGateway:
        def __init__(self):
            self.probes = []
            self.deliveries = []

        async def search_dialogs(self, session_path, query, limit=1):
            uname = query.lstrip("@")
            return [{"telegram_user_id": 99001 if uname == "cis_target" else 99002, "username": uname}]

        async def probe_spambot(self, session_path):
            self.probes.append(session_path)
            return {
                "ok": True,
                "limited": False,
                "reply_text": "Good news, no limits are currently applied to your account. You’re free as a bird!",
            }

        async def send_message(self, session_path, peer_id, text, reply_to=None, image_path=None):
            if "acc21" in str(session_path) and peer_id in (99001, "@cis_target"):
                raise RuntimeError(
                    "The account is limited (spam-reported) and cannot message non-contacts. Check @SpamBot"
                )
            self.deliveries.append((str(session_path), peer_id))
            return {"telegram_message_id": 8100 + len(self.deliveries), "sent_at": now}

    gw = _RegionalPeerFloodGateway()
    res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=5))
    assert res["sent"] == 2
    # acc21 was probed once via @SpamBot, NOT frozen globally, rotated cis_target to acc31, AND still sent us_target!
    assert len(gw.probes) == 1
    assert conn.execute("SELECT health FROM accounts WHERE id = 21").fetchone()["health"] == "active"
    assert ("data/sessions/acc31.session", 99001) in gw.deliveries
    assert ("data/sessions/acc21.session", 99002) in gw.deliveries


def test_spambot_active_restriction_freezes_warm_only_then_auto_heals_when_lifted(tmp_path):
    from app.accounts import check_all_accounts, list_accounts
    import app.outreach as outreach_mod

    conn = connect(tmp_path / "spambot_timer.db")
    init_db(conn)
    _seed_two_accounts(conn)

    camp = create_campaign(
        conn,
        name="[QA] SpamBot Active Timer",
        account_ids=[21, 31],
        status="running",
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    now = "2026-11-11T17:30:00"
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, assigned_account_id, current_step, status, created_at, updated_at
        ) VALUES (?, 77001, 'lead_one', 'Lead One', 'OneCo', 'SaaS', 'Hey there', 21, 0, 'pending', ?, ?)
        """,
        (camp["id"], now, now),
    )
    conn.commit()

    future_until = (datetime.now(timezone.utc) + timedelta(days=20)).strftime("%d %b %Y, %H:%M UTC")
    spambot_state = {
        "reply": f"The moderators have confirmed the report and your account is now limited until {future_until}.",
        "limited": True,
    }

    class _TimerGateway:
        async def session_health(self, session_path):
            return {"health": "active", "last_error": None}

        async def search_dialogs(self, session_path, query, limit=1):
            return [{"telegram_user_id": 77001, "username": "lead_one"}]

        async def probe_spambot(self, session_path):
            return {
                "ok": True,
                "limited": spambot_state["limited"],
                "reply_text": spambot_state["reply"],
            }

        async def send_message(self, session_path, peer_id, text, reply_to=None, image_path=None):
            if "acc21" in str(session_path) and spambot_state["limited"]:
                raise RuntimeError("PeerFloodError: Check @SpamBot")
            return {"telegram_message_id": 9501, "sent_at": now}

    gw = _TimerGateway()
    res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=5))
    assert res["sent"] == 1
    acc21 = conn.execute("SELECT health, last_error FROM accounts WHERE id = 21").fetchone()
    assert acc21["health"] == "frozen"
    assert acc21["last_error"].startswith("@SpamBot: The moderators have confirmed")
    accs_pub = {a["id"]: a for a in list_accounts(conn)}
    assert accs_pub[21]["connection_label"] == "Ограничен @SpamBot · только тёплые чаты"

    # Once Dec 3 passes and @SpamBot replies "free as a bird", check_all_accounts heals acc21 AND clears cache!
    spambot_state["limited"] = False
    spambot_state["reply"] = "Good news, no limits are currently applied to your account. You’re free as a bird!"
    asyncio.run(check_all_accounts(conn, gateway=gw))
    acc21_after = conn.execute("SELECT health, last_error FROM accounts WHERE id = 21").fetchone()
    assert acc21_after["health"] == "active"
    assert acc21_after["last_error"] is None

    from app.telegram_gateway import _parse_spambot_reply
    assert _parse_spambot_reply(
        "На ваш аккаунт наложены ограничения до 3 декабря. После этой даты никаких ограничений не останется."
    ) is True


def test_spambot_warm_only_does_not_starve_followups_behind_cold_row(tmp_path):
    conn = connect(tmp_path / "warm_nostarve.db")
    init_db(conn)
    _seed_two_accounts(conn)
    conn.execute(
        "UPDATE accounts SET health = 'frozen', last_error = 'Check @SpamBot' WHERE id IN (21, 31)"
    )
    _seed_prior_outgoing_msg(
        conn,
        account_id=21,
        peer_id=65002,
        username="warm_peer",
        text="Step 1 warm",
        sent_at="2026-11-10T10:00:00",
    )
    camp = create_campaign(
        conn,
        name="[QA] Warm Followup Queue",
        account_ids=[21],
        status="running",
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
            {"step_order": 2, "delay_hours": 1, "template_text": "Warm followup step 2"},
        ],
    )
    now = "2026-11-11T18:00:00"
    # Row 1: cold step 0 (must be skipped because acc21 is spambot_warm_only)
    # Row 2: warm step 1 (MUST STILL SEND in the same batch!)
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, sent_account_id, current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'WarmCo', 'SaaS', 'Cold text', ?, ?, ?, ?, ?, ?)
        """,
        [
            (camp["id"], 65001, "cold_peer", "Cold", None, 0, "pending", None, now, now),
            (camp["id"], 65002, "warm_peer", "Warm", 21, 1, "in_progress", "2026-11-10T10:00:00", now, now),
        ],
    )
    conn.commit()

    gw = RecordingGateway(
        live_messages_by_session_peer={
            ("data/sessions/acc21.session", 65002): [
                {"telegram_message_id": 101, "direction": "out", "text": "Step 1 warm", "sent_at": "2026-11-10T10:00:00"}
            ]
        }
    )
    res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=5, respect_delays=True))
    assert res["sent"] == 1
    assert len(gw.sent) == 1
    assert gw.sent[0]["peer_id"] == 65002
    cold_st = conn.execute("SELECT status, current_step FROM campaign_recipients WHERE username = 'cold_peer'").fetchone()
    warm_st = conn.execute("SELECT status, current_step FROM campaign_recipients WHERE username = 'warm_peer'").fetchone()
    assert cold_st["status"] == "pending" and cold_st["current_step"] == 0
    assert warm_st["status"] == "completed" and warm_st["current_step"] == 2


def test_delete_campaign_endpoint_blocks_running_and_deletes_completed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app

    monkeypatch.setenv("MCP_API_KEY", "test-mcp-secret-key")
    conn = connect(tmp_path / "del_camp.db")
    init_db(conn)
    _seed_two_accounts(conn)
    c_run = create_campaign(
        conn,
        name="[QA] Running",
        account_ids=[21],
        status="running",
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "Hi"}],
    )
    c_done = create_campaign(
        conn,
        name="[QA] Completed",
        account_ids=[21],
        status="completed",
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "Hi"}],
    )
    app = create_app(conn=conn)
    hdrs = {"Authorization": "Bearer test-mcp-secret-key"}
    with TestClient(app) as client:
        r_unauth = client.delete(f"/api/campaigns/{c_done['id']}")
        assert r_unauth.status_code == 401
        r_block = client.delete(f"/api/campaigns/{c_run['id']}", headers=hdrs)
        assert r_block.status_code == 400
        r_ok = client.delete(f"/api/campaigns/{c_done['id']}", headers=hdrs)
        assert r_ok.status_code == 200
        assert r_ok.json()["deleted"] is True
        ids_left = [c["id"] for c in client.get("/api/campaigns", headers=hdrs).json()]
        assert c_done["id"] not in ids_left
        assert c_run["id"] in ids_left


def test_followup_never_sends_duplicate_when_already_in_db_or_live_telegram(tmp_path):
    conn = connect(tmp_path / "no_dup_followup.db")
    init_db(conn)
    _seed_two_accounts(conn)

    camp = create_campaign(
        conn,
        name="SoftUGC — База Все2",
        account_ids=[21, 31],
        daily_limit=50,
        status="running",
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
            {"step_order": 2, "delay_hours": 24, "template_text": VLAD_STEP2_TEMPLATE},
            {
                "step_order": 3,
                "delay_hours": 24,
                "template_text": VLAD_STEP3_TEXT,
                "image_url": "/media/outreach/4fa85f083f9e2911.jpg",
            },
        ],
    )

    # Recipient 1 (peer 50101): current_step=2 in DB (rolled back), but Step 3 already exists in messages table
    # (even with straight apostrophe vs curly apostrophe).
    _seed_prior_outgoing_msg(
        conn,
        account_id=21,
        peer_id=50101,
        username="already_in_db",
        text="Hey, first touch",
        sent_at="2026-11-12T08:00:00",
    )
    dlg1_id = conn.execute("SELECT id FROM dialogs WHERE peer_id = 50101").fetchone()["id"]
    conn.executemany(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, ?, 'out', ?, ?, ?, ?)
        """,
        [
            (dlg1_id, 2002, VLAD_STEP2_TEMPLATE, "2026-11-13T08:05:00", "2026-11-13T08:05:00", "2026-11-13T08:05:00"),
            (dlg1_id, 2003, "You're doing me dirty mate... :(((", "2026-11-14T08:08:14", "2026-11-14T08:08:14", "2026-11-14T08:08:14"),
        ],
    )

    # Recipient 2 (peer 50102): current_step=2 in DB (rolled back), DB only has Step 1 & Step 2,
    # BUT live Telegram history via fetch_messages already has Step 3 sent at 08:08:14!
    _seed_prior_outgoing_msg(
        conn,
        account_id=31,
        peer_id=50102,
        username="already_in_live_tg",
        text="Hey, first touch 2",
        sent_at="2026-11-12T08:00:00",
    )
    dlg2_id = conn.execute("SELECT id FROM dialogs WHERE peer_id = 50102").fetchone()["id"]
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 3002, 'out', ?, '2026-11-13T08:05:00', '2026-11-13T08:05:00', '2026-11-13T08:05:00')
        """,
        (dlg2_id, VLAD_STEP2_TEMPLATE),
    )

    # Recipient 3 (peer 50103): current_step=2 in DB with stale last_sent_at (>24h ago),
    # BUT live Telegram shows Step 2 was actually sent 1 hour ago, so 24h delay has NOT elapsed!
    _seed_prior_outgoing_msg(
        conn,
        account_id=21,
        peer_id=50103,
        username="recent_step2_in_live_tg",
        text="Hey, first touch 3",
        sent_at="2026-11-12T08:00:00",
    )

    now_iso = utc_now()
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, sent_account_id, assigned_account_id, current_step, status,
            last_sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'TestCo', 'SaaS', 'Hey, saw TestCo — SoftUGC scales short-form video.', ?, ?, 2, 'in_progress', '2026-11-13T08:05:00', ?, ?)
        """,
        [
            (camp["id"], 50101, "already_in_db", "Already DB", 21, 21, now_iso, now_iso),
            (camp["id"], 50102, "already_in_live_tg", "Already Live", 31, 31, now_iso, now_iso),
            (camp["id"], 50103, "recent_step2_in_live_tg", "Recent Step2", 21, 21, now_iso, now_iso),
        ],
    )
    conn.commit()

    gw = RecordingGateway(
        live_messages_by_session_peer={
            ("data/sessions/acc31.session", 50102): [
                {"telegram_message_id": 3001, "direction": "out", "text": "Hey, first touch 2", "sent_at": "2026-11-12T08:00:00"},
                {"telegram_message_id": 3002, "direction": "out", "text": VLAD_STEP2_TEMPLATE, "sent_at": "2026-11-13T08:05:00"},
                {"telegram_message_id": 3003, "direction": "out", "text": VLAD_STEP3_TEXT, "sent_at": "2026-11-14T08:08:14"},
            ],
            ("data/sessions/acc21.session", 50103): [
                {"telegram_message_id": 4001, "direction": "out", "text": "Hey, first touch 3", "sent_at": "2026-11-12T08:00:00"},
                {"telegram_message_id": 4002, "direction": "out", "text": VLAD_STEP2_TEMPLATE, "sent_at": now_iso},
            ],
        }
    )

    res = asyncio.run(run_campaign_batch(conn, camp["id"], gateway=gw, max_send=10, respect_delays=True))
    # ZERO messages must be sent!
    assert res["sent"] == 0
    assert len(gw.sent) == 0

    rows = {
        r["username"]: dict(r)
        for r in conn.execute(
            "SELECT username, current_step, status, last_sent_at FROM campaign_recipients WHERE campaign_id = ?",
            (camp["id"],),
        ).fetchall()
    }
    # Recipients 1 and 2 must be auto-advanced to step 3 (completed) without re-sending
    assert rows["already_in_db"]["current_step"] == 3
    assert rows["already_in_db"]["status"] == "completed"
    assert rows["already_in_db"]["last_sent_at"] == "2026-11-14T08:08:14"

    assert rows["already_in_live_tg"]["current_step"] == 3
    assert rows["already_in_live_tg"]["status"] == "completed"
    assert rows["already_in_live_tg"]["last_sent_at"] == "2026-11-14T08:08:14"

    # Recipient 3 stays at current_step=2 (in_progress) with updated last_sent_at from live history
    assert rows["recent_step2_in_live_tg"]["current_step"] == 2
    assert rows["recent_step2_in_live_tg"]["status"] == "in_progress"
    assert rows["recent_step2_in_live_tg"]["last_sent_at"] == now_iso


def test_cloud_persistence_blocks_regressed_restore_and_unleased_background_backup(tmp_path, monkeypatch):
    import base64
    import gzip
    import app.cloud_persistence as cp

    # 1. Create a local DB where 2 recipients have already reached current_step=3 at 08:40
    local_db_path = tmp_path / "local_prod.db"
    lconn = connect(local_db_path)
    init_db(lconn)
    lconn.execute(
        "INSERT INTO campaigns (id, name, daily_limit, status, created_at, updated_at) VALUES (5, 'SoftUGC', 100, 'running', '2026-11-12T08:00:00', '2026-11-14T08:40:00')"
    )
    lconn.executemany(
        """
        INSERT INTO campaign_recipients (id, campaign_id, username, name, current_step, status, last_sent_at, created_at, updated_at)
        VALUES (?, 5, ?, ?, 3, 'completed', '2026-11-14T08:40:00', '2026-11-12T08:00:00', '2026-11-14T08:40:00')
        """,
        [
            (1, "user_one", "User One"),
            (2, "user_two", "User Two"),
        ],
    )
    lconn.commit()
    lconn.close()

    # 2. Create a stale DB where those 2 recipients are still at current_step=2,
    # even though someone logged in / updated kv_settings at 08:53 (newer timestamp, but regressed outreach steps!)
    stale_db_path = tmp_path / "stale_mac.db"
    sconn = connect(stale_db_path)
    init_db(sconn)
    sconn.execute(
        "INSERT INTO campaigns (id, name, daily_limit, status, created_at, updated_at) VALUES (5, 'SoftUGC', 100, 'running', '2026-11-12T08:00:00', '2026-11-14T08:53:00')"
    )
    sconn.executemany(
        """
        INSERT INTO campaign_recipients (id, campaign_id, username, name, current_step, status, last_sent_at, created_at, updated_at)
        VALUES (?, 5, ?, ?, 2, 'in_progress', '2026-11-13T08:40:00', '2026-11-12T08:00:00', '2026-11-13T08:40:00')
        """,
        [
            (1, "user_one", "User One"),
            (2, "user_two", "User Two"),
        ],
    )
    sconn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('dummy', '1', '2026-11-14T08:53:46')"
    )
    sconn.commit()
    sconn.close()

    stale_bundle = {
        "version": 1,
        "saved_at": "2026-11-14T08:53:49Z",
        "db_b64": base64.b64encode(stale_db_path.read_bytes()).decode("ascii"),
        "sessions": {},
        "outreach_media": {},
    }
    compressed_stale = gzip.compress(json.dumps(stale_bundle).encode("utf-8"))

    class FakeResp:
        def __init__(self, status_code: int, content: bytes = b""):
            self.status_code = status_code
            self.content = content
            self.text = ""

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, headers=None):
            return FakeResp(200, compressed_stale)

    monkeypatch.setattr(cp.httpx, "Client", FakeClient)
    monkeypatch.setattr(
        cp,
        "_resolve_r2_config",
        lambda conn=None: {"account_id": "a", "access_key": "k", "secret_key": "s", "bucket": "b"},
    )

    res = cp.restore_from_cloud(local_db_path, force=False)
    assert res["restored"] is False
    assert res["reason"] in ("local_db_newer", "local_outreach_progress_ahead")

    check_conn = connect(local_db_path)
    steps_after = [
        r["current_step"]
        for r in check_conn.execute("SELECT current_step FROM campaign_recipients ORDER BY id").fetchall()
    ]
    check_conn.close()
    assert steps_after == [3, 3]


# ---------------------------------------------------------------------------
# 14) Re-engage unread #5 cohort: Guard 3a/3b bypass & cleanup_and_unlock tests
# ---------------------------------------------------------------------------
def test_v5_reengage_unread_bypasses_guard3a_only_for_allowed_unreplied_campaign(tmp_path):
    conn = connect(tmp_path / "reengage_guard3a.db")
    init_db(conn)
    _seed_two_accounts(conn)

    # Campaign ID 5 (prior old base) and Campaign ID 22 (recent B2B)
    now = "2026-12-11T12:00:00"
    conn.execute(
        "INSERT INTO campaigns (id, name, account_id, account_ids_json, daily_limit, status, created_at, updated_at) "
        "VALUES (5, 'SoftUGC — База Все2', 21, '[21]', 40, 'paused', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO campaigns (id, name, account_id, account_ids_json, daily_limit, status, created_at, updated_at) "
        "VALUES (22, 'Whales EN — TG', 21, '[21]', 40, 'paused', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO campaigns (id, name, account_id, account_ids_json, daily_limit, status, created_at, updated_at) "
        "VALUES (27, 'SoftUGC — Реанимация EN (TG)', 21, '[21, 31]', 80, 'running', ?, ?)",
        (now, now),
    )
    conn.executemany(
        "INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at) VALUES (27, ?, ?, ?, ?)",
        [(1, 0, "{step1_text}", now), (2, 72, "Following up.", now)],
    )

    pitch_ok = (
        f"Hey,\n\nSaw CleanCo. Scaling content is slow.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )
    pitch_replied = (
        f"Hey,\n\nSaw ReplyCo. Paid ads get pricey.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )
    pitch_c22 = (
        f"Hey,\n\nSaw RecentCo. Creative fatigue hits fast.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )

    # Prior #5 completed (unread/unreplied) -> allowed for @clean_co
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (5, 501001, 'clean_co', 'Clean', 'CleanCo', ?, 1, 'completed', '2026-09-20T10:00:00', ?, ?)
        """,
        (pitch_ok, now, now),
    )
    # Prior #5 replied -> MUST STILL BE BLOCKED
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (5, 501002, 'replied_co', 'Replied', 'ReplyCo', ?, 1, 'replied', '2026-09-20T10:00:00', ?, ?)
        """,
        (pitch_replied, now, now),
    )
    # Prior #5 completed AND #22 completed -> MUST STILL BE BLOCKED (touched in #22)
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, last_sent_at, created_at, updated_at
        ) VALUES (?, 501003, 'recent_co', 'Recent', 'RecentCo', ?, 1, 'completed', ?, ?, ?)
        """,
        [
            (5, pitch_c22, "2026-09-20T10:00:00", now, now),
            (22, pitch_c22, "2026-12-05T10:00:00", now, now),
        ],
    )

    unlock_extra = json.dumps(
        {
            "allow_reengage_unread": True,
            "allow_reengage_from_campaign_id": 5,
            "reengage_unlocked_at": "2026-12-11T11:00:00",
        }
    )
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, extra_json, created_at, updated_at
        ) VALUES (27, ?, ?, ?, ?, ?, 0, 'pending', ?, ?, ?)
        """,
        [
            (501001, "clean_co", "Clean", "CleanCo", pitch_ok, unlock_extra, now, now),
            (501002, "replied_co", "Replied", "ReplyCo", pitch_replied, unlock_extra, now, now),
            (501003, "recent_co", "Recent", "RecentCo", pitch_c22, unlock_extra, now, now),
        ],
    )
    conn.commit()

    gw = RecordingGateway()
    res = asyncio.run(run_campaign_batch(conn, 27, gateway=gw, max_send=10))
    assert res["sent"] == 1
    assert len(gw.sent) == 1
    assert "CleanCo" in gw.sent[0]["text"]

    rows = {
        r["username"]: dict(r)
        for r in conn.execute(
            "SELECT username, status, current_step, error_text FROM campaign_recipients WHERE campaign_id = 27"
        ).fetchall()
    }
    assert rows["clean_co"]["status"] == "in_progress"
    assert rows["clean_co"]["current_step"] == 1
    assert rows["clean_co"]["error_text"] is None

    assert rows["replied_co"]["status"] == "completed"
    assert rows["replied_co"]["current_step"] == 0
    assert rows["replied_co"]["error_text"] == "Пропущен дубль: контакт уже получал аутрич"

    assert rows["recent_co"]["status"] == "completed"
    assert rows["recent_co"]["current_step"] == 0
    assert rows["recent_co"]["error_text"] == "Пропущен дубль: контакт уже получал аутрич"


def test_v5_guard3b_ignores_soft_deleted_and_pre_unlock_legacy_msgs_only(tmp_path):
    conn = connect(tmp_path / "reengage_guard3b.db")
    init_db(conn)
    _seed_two_accounts(conn)

    now = "2026-12-11T12:00:00"
    conn.execute(
        "INSERT INTO campaigns (id, name, account_id, account_ids_json, daily_limit, status, created_at, updated_at) "
        "VALUES (27, 'SoftUGC — Реанимация EN (TG)', 21, '[21, 31]', 80, 'running', ?, ?)",
        (now, now),
    )
    conn.executemany(
        "INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at) VALUES (27, ?, ?, ?, ?)",
        [(1, 0, "{step1_text}", now), (2, 72, "Following up.", now)],
    )

    pitch_deleted = (
        f"Hey,\n\nSaw SoftDel. Old message deleted.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )
    pitch_frozen = (
        f"Hey,\n\nSaw FrozenLegacy. Old frozen message kept in DB.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )
    pitch_exact = (
        f"Hey,\n\nSaw ExactDup. Exact new pitch already sent.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )
    pitch_post_unlock = (
        f"Hey,\n\nSaw PostUnlock. Post-unlock SoftUGC already sent.\n\n{SOFTUGC_PITCH_TEXT}\n\n{REVSHARE_OFFER_TEXT}"
    )

    # 1) Soft-deleted message -> ignored by Guard 3b
    dlg1 = _seed_prior_outgoing_msg(
        conn, account_id=21, peer_id=601001, username="soft_del_user", text=pitch_deleted, sent_at="2026-09-15T10:00:00"
    )
    conn.execute("UPDATE messages SET deleted_at = ?, deleted_by = 'reengage_cleanup' WHERE dialog_id = ?", (now, dlg1))

    # 2) Frozen pre-unlock legacy message (different text, contains 'softugc') -> ignored before reengage_unlocked_at
    _seed_prior_outgoing_msg(
        conn,
        account_id=31,
        peer_id=601002,
        username="frozen_leg_user",
        text="Hello! Old SoftUGC outreach from September.",
        sent_at="2026-09-15T10:00:00",
    )

    # 3) Pre-unlock message with EXACT same stripped_rendered text -> STILL BLOCKED
    _seed_prior_outgoing_msg(
        conn,
        account_id=31,
        peer_id=601003,
        username="exact_dup_user",
        text=f"  {pitch_exact}  ",
        sent_at="2026-09-15T10:00:00",
    )

    # 4) Post-unlock legacy marker message -> STILL BLOCKED
    _seed_prior_outgoing_msg(
        conn,
        account_id=31,
        peer_id=601004,
        username="post_unlock_user",
        text="Hey! Quick follow up on SoftUGC today.",
        sent_at="2026-12-11T11:30:00",
    )

    unlock_extra = json.dumps(
        {
            "allow_reengage_unread": True,
            "allow_reengage_from_campaign_id": 5,
            "reengage_unlocked_at": "2026-12-11T11:00:00",
        }
    )
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, step1_text,
            current_step, status, extra_json, created_at, updated_at
        ) VALUES (27, ?, ?, 'Founder', ?, ?, 0, 'pending', ?, ?, ?)
        """,
        [
            (601001, "soft_del_user", "SoftDel", pitch_deleted, "", now, now),
            (601002, "frozen_leg_user", "FrozenLegacy", pitch_frozen, unlock_extra, now, now),
            (601003, "exact_dup_user", "ExactDup", pitch_exact, unlock_extra, now, now),
            (601004, "post_unlock_user", "PostUnlock", pitch_post_unlock, unlock_extra, now, now),
        ],
    )
    conn.commit()

    gw = RecordingGateway()
    res = asyncio.run(run_campaign_batch(conn, 27, gateway=gw, max_send=10))
    assert res["sent"] == 2
    sent_texts = [item["text"] for item in gw.sent]
    assert any("SoftDel" in t for t in sent_texts)
    assert any("FrozenLegacy" in t for t in sent_texts)
    assert not any("ExactDup" in t for t in sent_texts)
    assert not any("PostUnlock" in t for t in sent_texts)

    rows = {
        r["username"]: dict(r)
        for r in conn.execute(
            "SELECT username, status, current_step, sent_account_id FROM campaign_recipients WHERE campaign_id = 27"
        ).fetchall()
    }
    assert rows["soft_del_user"]["current_step"] == 1
    assert rows["frozen_leg_user"]["current_step"] == 1
    # Guard 3b synced exact_dup_user and post_unlock_user without sending
    assert rows["exact_dup_user"]["status"] == "in_progress"
    assert rows["exact_dup_user"]["sent_account_id"] == 31
    assert rows["post_unlock_user"]["status"] == "in_progress"
    assert rows["post_unlock_user"]["sent_account_id"] == 31


def test_select_unread_reengage_candidates_and_cleanup_apply(tmp_path):
    from leadgen.reengage_cleanup_and_unlock import (
        run_cleanup_and_unlock,
        select_unread_reengage_candidates,
    )

    conn = connect(tmp_path / "reengage_cohort.db")
    init_db(conn)
    dlg_cols = {r[1] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()}
    if "read_outbox_max_id" not in dlg_cols:
        conn.execute("ALTER TABLE dialogs ADD COLUMN read_outbox_max_id INTEGER DEFAULT 0")
    cr_cols = {r[1] for r in conn.execute("PRAGMA table_info(campaign_recipients)").fetchall()}
    if "read_at" not in cr_cols:
        conn.execute("ALTER TABLE campaign_recipients ADD COLUMN read_at TEXT")
    now = "2026-12-11T12:00:00"
    conn.executemany(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, health, access_scope, provider,
            session_string, telegram_username, telegram_name,
            daily_limit, sent_today, sent_date, created_at, updated_at
        ) VALUES (?, ?, ?, 'connected', ?, 'workspace', 'telegram', 'dummy_ss', ?, 'Acc', 20, 0, '2026-12-11', ?, ?)
        """,
        [
            (27, "+10000000027", "data/sessions/27.session", "active", "acc27", now, now),
            (32, "+10000000032", "data/sessions/32.session", "frozen", "acc32", now, now),
        ],
    )
    conn.executemany(
        "INSERT INTO campaigns (id, name, account_id, account_ids_json, daily_limit, status, created_at, updated_at) "
        "VALUES (?, ?, 27, '[27]', 40, 'paused', ?, ?)",
        [
            (5, "SoftUGC — База Все2", now, now),
            (22, "Whales EN — TG", now, now),
            (27, "SoftUGC — Реанимация EN (TG)", now, now),
        ],
    )
    conn.executemany(
        "INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at) VALUES (27, ?, ?, ?, ?)",
        [(1, 0, "{step1_text}", now), (2, 72, "Following up.", now)],
    )

    # Prior CRs in #5 and #22
    # 1. u_active_unread: in #5 only, unread dialog on active acc 27 -> INCLUDED
    # 2. u_frozen_unread: in #5 only, dialog on frozen acc 32 -> INCLUDED
    # 3. u_live_read: in #5 only, unread in DB, but live TG says read -> live_read_skip
    # 4. u_live_replied: in #5 only, unread in DB, but live TG says replied -> live_replied_skip
    # 5. u_read_ro: in #5 only, dialog read_outbox_max_id=50 -> EXCLUDED (db_read)
    # 6. u_replied_in_msg: in #5 only, incoming message in messages -> EXCLUDED (db_replied)
    # 7. u_c22: in #5 AND #22 -> EXCLUDED (other_prior_campaign)
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, username, name, company, step1_text, current_step, status,
            sent_account_id, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, 'Name', 'Co', 'old pitch', 1, 'completed', ?, '2026-09-20T10:00:00', ?, ?)
        """,
        [
            (5, "u_active_unread", 27, now, now),
            (5, "u_frozen_unread", 32, now, now),
            (5, "u_live_read", 27, now, now),
            (5, "u_live_replied", 27, now, now),
            (5, "u_read_ro", 27, now, now),
            (5, "u_replied_in_msg", 27, now, now),
            (5, "u_c22", 27, now, now),
            (22, "u_c22", 27, now, now),
        ],
    )

    # Dialogs
    conn.executemany(
        """
        INSERT INTO dialogs (
            id, account_id, peer_type, peer_id, username, title,
            last_from_peer, read_outbox_max_id, last_message_at, last_message_preview, created_at, updated_at
        ) VALUES (?, ?, 'user', ?, ?, ?, 0, ?, '2026-09-20T10:00:00', 'Hello', ?, ?)
        """,
        [
            (1, 27, 701, "u_active_unread", "u_active_unread", 0, now, now),
            (2, 32, 702, "u_frozen_unread", "u_frozen_unread", 0, now, now),
            (3, 27, 703, "u_read_ro", "u_read_ro", 50, now, now),
            (4, 27, 704, "u_replied_in_msg", "u_replied_in_msg", 0, now, now),
        ],
    )
    conn.executemany(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, '2026-09-20T10:00:00', ?, ?)
        """,
        [
            (1, 10, "out", "old msg", now, now),
            (2, 20, "out", "old msg frozen", now, now),
            (4, 40, "out", "old msg", now, now),
            (4, 41, "in", "Sure send deck", now, now),
        ],
    )

    # #27 skipped rows
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, username, name, company, step1_text, current_step, status, error_text, created_at, updated_at
        ) VALUES (27, ?, 'Name', ?, 'Hey, new SoftUGC v3 pitch', 0, 'completed', 'Пропущен дубль: контакт уже получал аутрич', ?, ?)
        """,
        [
            ("u_active_unread", "ActiveCo", now, now),
            ("u_frozen_unread", "FrozenCo", now, now),
            ("u_live_read", "LiveReadCo", now, now),
            ("u_live_replied", "LiveReplyCo", now, now),
            ("u_read_ro", "ReadCo", now, now),
            ("u_replied_in_msg", "ReplyCo", now, now),
            ("u_c22", "C22Co", now, now),
        ],
    )
    conn.commit()

    sel = select_unread_reengage_candidates(conn, campaign_id=27, prior_campaign_id=5)
    assert sel["total_skipped_in_campaign"] == 7
    assert sel["selected_count"] == 4
    assert {c["username"] for c in sel["candidates"]} == {
        "u_active_unread",
        "u_frozen_unread",
        "u_live_read",
        "u_live_replied",
    }
    assert sel["excluded_reasons"]["db_read"] == 1
    assert sel["excluded_reasons"]["db_replied"] == 1
    assert sel["excluded_reasons"]["other_prior_campaign"] == 1

    async def fake_inspect_delete(aid, cand, *, apply_mode, cutoff_date):
        assert aid == 27
        if cand["username"] == "u_active_unread":
            return {"outcome": "deleted_and_unlock", "deleted_count": 2}
        if cand["username"] == "u_live_read":
            return {"outcome": "live_read_skip", "deleted_count": 0}
        if cand["username"] == "u_live_replied":
            return {"outcome": "live_replied_skip", "deleted_count": 0}
        raise AssertionError(f"Unexpected candidate: {cand}")

    rep = asyncio.run(
        run_cleanup_and_unlock(
            conn,
            campaign_id=27,
            prior_campaign_id=5,
            apply_mode=True,
            inspect_delete_fn=fake_inspect_delete,
        )
    )
    assert rep["unlocked_count"] == 2
    assert rep["tg_messages_deleted_total"] == 2
    assert rep["db_messages_soft_deleted"] == 2
    assert rep["outcome_counts"] == {
        "deleted_and_unlock": 1,
        "frozen_sender_new_chat_unlock": 1,
        "live_read_skip": 1,
        "live_replied_skip": 1,
    }

    # Verify DB messages soft-deleted and live-skip error_text recorded while staying completed
    del_rows = conn.execute("SELECT dialog_id, deleted_by FROM messages WHERE direction = 'out' AND dialog_id IN (1, 2)").fetchall()
    assert len(del_rows) == 2 and all(r["deleted_by"] == "reengage_cleanup" for r in del_rows)
    skip_rows = {
        r["username"]: dict(r)
        for r in conn.execute("SELECT username, status, error_text FROM campaign_recipients WHERE campaign_id = 27").fetchall()
    }
    assert skip_rows["u_live_read"]["status"] == "completed"
    assert "прочитал в TG" in skip_rows["u_live_read"]["error_text"]
    assert skip_rows["u_live_replied"]["status"] == "completed"
    assert "ответил в TG" in skip_rows["u_live_replied"]["error_text"]

    gw = RecordingGateway()
    send_res = asyncio.run(run_campaign_batch(conn, 27, gateway=gw, max_send=10))
    assert send_res["sent"] == 2
    assert len(gw.sent) == 2


def test_tg_cold_antiburst_20_to_35_min_and_followup_exempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app.outreach import (
        TG_MAX_COLD_INTERVAL_SECONDS,
        TG_MIN_COLD_INTERVAL_SECONDS,
        _tg_cold_interval_seconds,
    )

    monkeypatch.delenv("CRMTG_FORCE_NO_JITTER", raising=False)
    monkeypatch.delenv("TG_MIN_COLD_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("TG_MAX_COLD_INTERVAL_SECONDS", raising=False)

    assert TG_MIN_COLD_INTERVAL_SECONDS == 1200
    assert TG_MAX_COLD_INTERVAL_SECONDS == 2100
    intervals = {
        _tg_cold_interval_seconds(21, f"2026-12-11T17:0{i}:00+00:00")
        for i in range(10)
    }
    assert all(1200 <= sec <= 2100 for sec in intervals)
    assert len(intervals) >= 4

    conn = connect(tmp_path / "cold_antiburst.db")
    init_db(conn)
    t0 = datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc)
    now_iso = t0.isoformat()
    conn.execute(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, health, telegram_name,
            daily_limit, sent_today, sent_date, created_at, updated_at
        ) VALUES (21, '+10000000021', 'data/sessions/acc21.session', 'connected', 'active', 'Outreach Acc 21', 20, 0, '2026-12-11', ?, ?)
        """,
        (now_iso, now_iso),
    )
    camp = create_campaign(
        conn,
        name="[QA] TG Cold Anti-Burst",
        account_ids=[21],
        status="running",
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
            {"step_order": 2, "delay_hours": 1, "template_text": "Following up on SoftUGC"},
        ],
    )
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, current_step, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'AntiBurstCo', 'SaaS', 'Hey — testing SoftUGC outreach', 0, 'pending', ?, ?)
        """,
        [
            (camp["id"], 400101, "cold_target_1", "Cold One", now_iso, now_iso),
            (camp["id"], 400102, "cold_target_2", "Cold Two", now_iso, now_iso),
        ],
    )
    conn.commit()

    prior_iso = (t0 - timedelta(hours=3)).isoformat()

    class _ClockGateway(RecordingGateway):
        def __init__(self, sent_at_iso: str, **kwargs):
            super().__init__(**kwargs)
            self.sent_at_iso = sent_at_iso

        async def send_message(self, session_path: str, peer_id, text: str, reply_to=None, image_path=None):
            res = await super().send_message(
                session_path, peer_id, text, reply_to=reply_to, image_path=image_path
            )
            res["sent_at"] = self.sent_at_iso
            return res

    gw = _ClockGateway(
        t0.isoformat(),
        live_messages_by_session_peer={
            ("data/sessions/acc21.session", 400199): [
                {
                    "telegram_message_id": 101,
                    "direction": "out",
                    "text": "Hey — initial SoftUGC message",
                    "sent_at": prior_iso,
                }
            ]
        },
    )

    res_t0 = asyncio.run(
        run_campaign_batch(
            conn,
            camp["id"],
            gateway=gw,
            max_send=5,
            respect_delays=True,
            pace_across_schedule=True,
            now_dt=t0,
        )
    )
    assert res_t0["sent"] == 1
    assert len(gw.sent) == 1

    # 10 min later (< 1200s minimum cold interval): second cold lead MUST wait
    t10 = t0 + timedelta(minutes=10)
    gw.sent_at_iso = t10.isoformat()
    res_t10 = asyncio.run(
        run_campaign_batch(
            conn,
            camp["id"],
            gateway=gw,
            max_send=5,
            respect_delays=True,
            pace_across_schedule=True,
            now_dt=t10,
        )
    )
    assert res_t10["sent"] == 0
    assert len(gw.sent) == 1

    # 36 min later (> 2100s max cold interval): second cold lead sends cleanly
    t36 = t0 + timedelta(minutes=36)
    gw.sent_at_iso = t36.isoformat()
    res_t36 = asyncio.run(
        run_campaign_batch(
            conn,
            camp["id"],
            gateway=gw,
            max_send=5,
            respect_delays=True,
            pace_across_schedule=True,
            now_dt=t36,
        )
    )
    assert res_t36["sent"] == 1
    assert len(gw.sent) == 2

    # 1 min after second cold send (account 21 is cold-blocked again), a due Step 1 follow-up IS exempt
    t37 = t36 + timedelta(minutes=1)
    gw.sent_at_iso = t37.isoformat()
    _seed_prior_outgoing_msg(
        conn,
        account_id=21,
        peer_id=400199,
        username="fu_exempt",
        text="Hey — initial SoftUGC message",
        sent_at=prior_iso,
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            sent_account_id, assigned_account_id, current_step, status,
            last_sent_at, created_at, updated_at
        ) VALUES (?, 400199, 'fu_exempt', 'Followup Exempt', 'ExemptCo', 'SaaS', 21, 21, 1, 'in_progress', ?, ?, ?)
        """,
        (camp["id"], prior_iso, now_iso, now_iso),
    )
    conn.commit()

    res_t37 = asyncio.run(
        run_campaign_batch(
            conn,
            camp["id"],
            gateway=gw,
            max_send=5,
            respect_delays=True,
            pace_across_schedule=True,
            now_dt=t37,
        )
    )
    assert res_t37["sent"] == 1
    assert len(gw.sent) == 3
    assert int(gw.sent[-1]["peer_id"]) == 400199


def test_autopilot_tick_global_expired_spambot_sweep_heals_unassigned_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app.outreach import (
        get_account_cooldown_until,
        run_autopilot_tick,
        set_account_cooldown_until,
    )

    monkeypatch.delenv("CRMTG_FORCE_NO_JITTER", raising=False)
    conn = connect(tmp_path / "global_heal.db")
    init_db(conn)
    now_dt = datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc)
    now_iso = now_dt.isoformat()

    # #32 is frozen with an expired @SpamBot limit and NOT assigned to any campaign
    conn.executemany(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, health, last_error, telegram_name,
            daily_limit, sent_today, sent_date, created_at, updated_at
        ) VALUES (?, ?, ?, 'connected', ?, ?, ?, 20, 0, '2026-12-11', ?, ?)
        """,
        [
            (
                32,
                "+10000000032",
                "data/sessions/acc32.session",
                "frozen",
                "@SpamBot: Your account is now limited until 3 Dec 2026, 11:04 UTC.",
                "Tim Korznikov",
                now_iso,
                now_iso,
            ),
            (
                33,
                "+10000000033",
                "data/sessions/acc33.session",
                "active",
                None,
                "Active Acc 33",
                now_iso,
                now_iso,
            ),
        ],
    )
    set_account_cooldown_until(conn, 32, "2026-12-03T11:04:00Z")
    create_campaign(
        conn,
        name="[QA] Active Camp",
        account_ids=[33],
        status="running",
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    conn.commit()

    class _AutoHealGateway(RecordingGateway):
        def __init__(self):
            super().__init__()
            self.probed_sessions: list[str] = []

        async def probe_spambot(self, session_path: str):
            self.probed_sessions.append(session_path)
            return {
                "ok": True,
                "limited": False,
                "reply_text": "Good news, no limits are currently applied to your account. You’re free as a bird!",
            }

    gw = _AutoHealGateway()
    asyncio.run(run_autopilot_tick(conn, gateway=gw, force=True, now_dt=now_dt))

    assert gw.probed_sessions == ["data/sessions/acc32.session"]
    acc32 = conn.execute("SELECT health, last_error FROM accounts WHERE id = 32").fetchone()
    assert acc32["health"] == "active"
    assert acc32["last_error"] is None
    assert get_account_cooldown_until(conn, 32, now_dt=now_dt) is None


def test_ro_preflight_session_offloads_checks_and_isolates_ro_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import os
    import sqlite3 as _sqlite3
    from app.outreach import _resolve_and_hydrate_ro_preflight_session

    ro_sess_file = tmp_path / "phone_checker_1.session"
    with _sqlite3.connect(ro_sess_file) as sconn:
        sconn.execute("CREATE TABLE sessions (dc_id INTEGER, server_address TEXT, port INTEGER, auth_key BLOB, takeout_id INTEGER)")
        sconn.execute(
            "INSERT INTO sessions VALUES (2, '149.154.167.51', 443, ?, NULL)",
            (os.urandom(256),),
        )
        sconn.commit()
    assert ro_sess_file.is_file()

    monkeypatch.setenv("OUTREACH_RO_CHECKER_SESSION", str(ro_sess_file))
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")

    conn = connect(tmp_path / "ro_preflight.db")
    init_db(conn)
    _seed_two_accounts(conn)
    now_dt = datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc)
    now_iso = now_dt.isoformat()
    camp = create_campaign(
        conn,
        name="[QA] RO Preflight Offload",
        account_ids=[21],
        status="running",
        steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
    )
    conn.executemany(
        """
        INSERT INTO campaign_recipients (
            campaign_id, telegram_user_id, username, name, company, category,
            step1_text, current_step, status, created_at, updated_at
        ) VALUES (?, NULL, ?, ?, 'RoTestCo', 'SaaS', 'Hey — SoftUGC RO offload test', 0, 'pending', ?, ?)
        """,
        [
            (camp["id"], "ro_target_1", "RO One", now_iso, now_iso),
            (camp["id"], "ro_target_2", "RO Two", now_iso, now_iso),
        ],
    )
    conn.commit()

    class _RoOffloadGateway(RecordingGateway):
        def __init__(self, *, fail_ro_req: bool = False):
            super().__init__()
            self.fail_ro_req = fail_ro_req
            self.search_calls: list[str] = []
            self.req_calls: list[str] = []
            self.safety_calls: list[str] = []
            self._sessions_strings: dict[str, str] = {}
            self._proxies: dict[str, str] = {}
            self.device_profiles: dict[str, dict] = {}

        def get_session_string(self, path: str) -> str | None:
            return self._sessions_strings.get(path)

        def set_session_string(self, path: str, ss: str) -> None:
            self._sessions_strings[path] = ss

        def set_proxy(self, path: str, url: str) -> None:
            self._proxies[path] = url

        def set_device_profile(self, path: str, **kwargs) -> None:
            self.device_profiles[path] = dict(kwargs)

        async def search_dialogs(self, session_path: str, query: str, limit: int = 30) -> list:
            self.search_calls.append(session_path)
            return await super().search_dialogs(session_path, query, limit=limit)

        async def get_requirements_to_contact(self, session_path: str, targets: list[str]) -> dict:
            self.req_calls.append(session_path)
            if self.fail_ro_req and session_path == str(ro_sess_file):
                raise GatewayError("FloodWait: A wait of 500 seconds is required")
            return {t: {"kind": "free", "stars_amount": 0} for t in targets}

        async def inspect_recipient_safety(self, session_path: str, target: str, max_inactive_days: int = 30) -> dict:
            self.safety_calls.append(session_path)
            return {"safe": True, "bucket": "active", "skip_reason": ""}

    # 1) Normal batch: RO preflight session handles search/req/safety while sender sends
    gw_ok = _RoOffloadGateway(fail_ro_req=False)
    hydrated = _resolve_and_hydrate_ro_preflight_session(conn, gw_ok)
    assert hydrated == str(ro_sess_file)
    assert gw_ok.get_session_string(str(ro_sess_file))
    assert str(ro_sess_file) in gw_ok.device_profiles

    res_ok = asyncio.run(
        run_campaign_batch(conn, camp["id"], gateway=gw_ok, max_send=1, now_dt=now_dt)
    )
    assert res_ok["sent"] == 1
    assert gw_ok.search_calls == [str(ro_sess_file)]
    assert gw_ok.req_calls == [str(ro_sess_file)]
    assert gw_ok.safety_calls == [str(ro_sess_file)]
    assert gw_ok.sent[0]["session_path"] == "data/sessions/acc21.session"

    # 2) Failing RO session error disables RO preflight gracefully without hurting sender #21
    gw_err = _RoOffloadGateway(fail_ro_req=True)
    res_err = asyncio.run(
        run_campaign_batch(conn, camp["id"], gateway=gw_err, max_send=1, now_dt=now_dt)
    )
    assert res_err["sent"] == 1
    assert gw_err.search_calls == [str(ro_sess_file)]
    assert gw_err.req_calls == [str(ro_sess_file)]
    assert gw_err.safety_calls == ["data/sessions/acc21.session"]
    acc21 = conn.execute("SELECT health, last_error FROM accounts WHERE id = 21").fetchone()
    assert acc21["health"] == "active"
    assert acc21["last_error"] is None



