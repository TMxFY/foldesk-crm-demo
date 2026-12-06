from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

import pytest

from app.ai_inbox import (
    apply_intent_side_effects,
    backfill_waiting_videos_from_inbox,
    classify_incoming_intent,
    ensure_ai_inbox_columns,
    find_hot_sla_breaches,
    generate_grounded_reply_draft,
    generate_grounded_reply_draft_async,
    has_needy_language,
    maybe_auto_transcribe_message,
    reclassify_recent_noise_dialogs,
)
from app.db import connect, init_db, utc_now
from app.digest import send_sla_breach_alerts
from app.inbox import apply_incoming, get_inbox_counts, list_inbox, list_unified_inbox


def _seed_account(conn: sqlite3.Connection, *, phone: str = "+905551112233", tg_uid: int = 1001, username: str = "softugc_sender") -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at,
            health, updated_at, daily_limit, sent_today, provider
        ) VALUES (?, 'data/sessions/test_wave_c.session', 'connected', ?, ?, 'SoftUGC Sender', ?, 'active', ?, 25, 0, 'telegram')
        """,
        (phone, tg_uid, username, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_lead(
    conn: sqlite3.Connection,
    account_id: int,
    *,
    tg_uid: int,
    username: str,
    name: str,
    status: str = "talking",
    company: str | None = "GlowApp",
    niche: str | None = "Consumer AI",
    url: str | None = "https://glowapp.io",
    lead_source: str | None = "treg_apollo",
    snooze_until: str | None = None,
    snooze_cancel_on_reply: int = 1,
) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO leads (
            account_id, telegram_user_id, username, name, status,
            company, niche, url, lead_source, snooze_until, snooze_cancel_on_reply,
            created_at, updated_at, provider
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'telegram')
        """,
        (
            account_id,
            tg_uid,
            username,
            name,
            status,
            company,
            niche,
            url,
            lead_source,
            snooze_until,
            snooze_cancel_on_reply,
            now,
            now,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_campaign_recipient(
    conn: sqlite3.Connection,
    *,
    lead_id: int,
    tg_uid: int,
    username: str,
    status: str = "in_progress",
    current_step: int = 1,
) -> int:
    now = utc_now()
    camp_id = conn.execute(
        """
        INSERT INTO campaigns (name, status, created_at, updated_at)
        VALUES ('Wave C Test Campaign', 'running', ?, ?)
        """,
        (now, now),
    ).lastrowid
    rec_id = conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username,
            status, current_step, last_sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (camp_id, lead_id, tg_uid, username, status, current_step, now, now, now),
    ).lastrowid
    conn.commit()
    return int(rec_id)


def test_ensure_ai_inbox_columns_idempotent_and_readonly_safe(tmp_path: Path):
    db_path = tmp_path / "ai_cols.db"
    conn = connect(db_path)
    init_db(conn)

    # Read-only connection before migration must NOT raise
    ro_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        ensure_ai_inbox_columns(ro_conn)
    finally:
        ro_conn.close()

    # Writable connection adds all 5 required dialog columns idempotently
    ensure_ai_inbox_columns(conn)
    ensure_ai_inbox_columns(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()}
    assert {
        "ai_intent",
        "ai_intent_confidence",
        "ai_intent_updated_at",
        "sla_alerted_at",
        "ooo_return_date",
    }.issubset(cols)
    conn.close()


def test_classify_incoming_intent_ru_en_and_llm_refinement():
    # Hot positive EN + RU
    r_hot_en = classify_incoming_intent("Sounds great, let's book a quick 15 min call!")
    assert r_hot_en["intent"] == "hot_positive"
    assert r_hot_en["is_hot"] is True
    assert r_hot_en["confidence"] >= 0.85

    r_hot_ru = classify_incoming_intent("Интересно! Давайте созвонимся обсудить детали")
    assert r_hot_ru["intent"] == "hot_positive"
    assert r_hot_ru["is_hot"] is True

    # Pricing question EN + RU
    r_price_en = classify_incoming_intent("How much do you charge per month for pricing?")
    assert r_price_en["intent"] == "pricing_question"
    assert r_price_en["is_hot"] is True

    r_price_ru = classify_incoming_intent("Сколько стоит и какой прайс на 30 роликов?")
    assert r_price_ru["intent"] == "pricing_question"
    assert r_price_ru["is_hot"] is True

    # Demo request EN + RU
    r_demo_en = classify_incoming_intent("Can you send over 3 demo reels and case studies?")
    assert r_demo_en["intent"] == "demo_request"
    assert r_demo_en["is_hot"] is True

    r_demo_ru = classify_incoming_intent("Скиньте пожалуйста примеры роликов и кейсы")
    assert r_demo_ru["intent"] == "demo_request"
    assert r_demo_ru["is_hot"] is True

    # Objection EN + RU
    r_obj_en = classify_incoming_intent("We already have an in-house team and tried AI before")
    assert r_obj_en["intent"] == "objection"
    assert r_obj_en["is_hot"] is False

    r_obj_ru = classify_incoming_intent("У нас уже есть агентство, сомневаюсь в ИИ")
    assert r_obj_ru["intent"] == "objection"
    assert r_obj_ru["is_hot"] is False

    # Later / OOO with date extraction EN + RU
    r_ooo_en = classify_incoming_intent("I'm out of office until 2026-12-15, reach out after")
    assert r_ooo_en["intent"] == "later_ooo"
    assert r_ooo_en["ooo_return_date"] == "2026-12-15"
    assert r_ooo_en["is_hot"] is False

    r_ooo_ru = classify_incoming_intent("Сейчас в отпуске, вернусь 10.01.2027, напишите позже")
    assert r_ooo_ru["intent"] == "later_ooo"
    assert r_ooo_ru["ooo_return_date"] == "2027-01-10"
    assert r_ooo_ru["is_hot"] is False

    # Not interested must NEVER be misclassified as hot_positive despite word "interested"
    r_no_en = classify_incoming_intent("No thanks, not interested at all. Unsubscribe.")
    assert r_no_en["intent"] == "not_interested"
    assert r_no_en["is_hot"] is False

    r_no_ru = classify_incoming_intent("Не интересно, больше не пишите")
    assert r_no_ru["intent"] == "not_interested"
    assert r_no_ru["is_hot"] is False

    # Noise
    r_noise = classify_incoming_intent("👍")
    assert r_noise["intent"] == "noise"
    assert r_noise["is_hot"] is False

    # Optional LLM refinement on ambiguous text
    r_llm = classify_incoming_intent(
        "Maybe we could evaluate Q3 creator spend soon",
        llm_fn=lambda _txt: {"intent": "hot_positive", "confidence": 0.88},
    )
    assert r_llm["intent"] == "hot_positive"
    assert r_llm["is_hot"] is True

    # Broken llm_fn must NEVER throw
    def _boom(_txt: str):
        raise RuntimeError("llm down")

    r_safe = classify_incoming_intent("Hmm interesting maybe later", llm_fn=_boom)
    assert r_safe["intent"] in {
        "hot_positive",
        "pricing_question",
        "demo_request",
        "objection",
        "later_ooo",
        "not_interested",
        "noise",
    }


def test_apply_intent_side_effects_dnc_and_ooo_snooze(tmp_path: Path):
    conn = connect(tmp_path / "side_effects.db")
    init_db(conn)
    acc_id = _seed_account(conn)

    # Lead 1: not_interested -> stops active outreach recipients & marks DNC
    lead1 = _seed_lead(conn, acc_id, tg_uid=5101, username="optout_founder", name="Opt Out")
    rec1 = _seed_campaign_recipient(conn, lead_id=lead1, tg_uid=5101, username="optout_founder", status="in_progress")
    rec2 = _seed_campaign_recipient(conn, lead_id=lead1, tg_uid=5101, username="optout_founder", status="pending", current_step=0)
    now = utc_now()
    dlg1 = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, created_at, updated_at
        ) VALUES (?, 'user', 5101, 'optout_founder', 'Opt Out', 'telegram', 0, 1, ?, 'Not interested', 1, 0, ?, ?, ?)
        """,
        (acc_id, now, lead1, now, now),
    ).lastrowid
    conn.commit()

    res_dnc = apply_intent_side_effects(
        conn,
        int(dlg1),
        classify_incoming_intent("Not interested, stop messaging me please"),
    )
    assert res_dnc["ok"] is True
    assert res_dnc["dnc_marked"] is True
    assert res_dnc["stopped_recipients"] == 2

    l1_row = conn.execute("SELECT status, do_not_contact FROM leads WHERE id = ?", (lead1,)).fetchone()
    assert int(l1_row["do_not_contact"]) == 1
    assert l1_row["status"] == "lost"

    for rid in (rec1, rec2):
        rrow = conn.execute("SELECT status, error_text FROM campaign_recipients WHERE id = ?", (rid,)).fetchone()
        assert rrow["status"] == "failed"
        assert rrow["error_text"] == "dnc_not_interested"

    # Lead 2: later_ooo with return_date -> sets leads.snooze_until = return_date + 1d, snooze_cancel_on_reply = 1
    lead2 = _seed_lead(conn, acc_id, tg_uid=5102, username="ooo_cmo", name="OOO CMO")
    dlg2 = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, created_at, updated_at
        ) VALUES (?, 'user', 5102, 'ooo_cmo', 'OOO CMO', 'telegram', 0, 1, ?, 'OOO until 2026-12-15', 1, 0, ?, ?, ?)
        """,
        (acc_id, now, lead2, now, now),
    ).lastrowid
    conn.commit()

    res_ooo = apply_intent_side_effects(
        conn,
        int(dlg2),
        classify_incoming_intent("I am out of office until 2026-12-15"),
    )
    assert res_ooo["ok"] is True
    assert res_ooo["ooo_return_date"] == "2026-12-15"
    assert str(res_ooo["snooze_until"]).startswith("2026-12-16")

    l2_row = conn.execute("SELECT snooze_until, snooze_cancel_on_reply FROM leads WHERE id = ?", (lead2,)).fetchone()
    assert str(l2_row["snooze_until"]).startswith("2026-12-16")
    assert int(l2_row["snooze_cancel_on_reply"]) == 1

    d2_row = conn.execute("SELECT ai_intent, ooo_return_date FROM dialogs WHERE id = ?", (dlg2,)).fetchone()
    assert d2_row["ai_intent"] == "later_ooo"
    assert d2_row["ooo_return_date"] == "2026-12-15"
    conn.close()


def test_apply_incoming_triage_gate_c_and_snooze_auto_cancel(tmp_path: Path):
    conn = connect(tmp_path / "apply_inc.db")
    init_db(conn)
    acc_id = _seed_account(conn)

    # Real DB lead with active snooze_until and snooze_cancel_on_reply=1
    future_snooze = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    lead_id = _seed_lead(
        conn,
        acc_id,
        tg_uid=6201,
        username="whale_buyer",
        name="Whale Buyer",
        snooze_until=future_snooze,
        snooze_cancel_on_reply=1,
    )

    out_dlg = apply_incoming(
        conn,
        acc_id,
        {
            "telegram_user_id": 6201,
            "peer_type": "user",
            "direction": "in",
            "username": "whale_buyer",
            "name": "Whale Buyer",
            "telegram_message_id": 101,
            "text": "Hey! How much does SoftUGC cost for 30 videos/mo?",
            "sent_at": utc_now(),
        },
    )
    assert out_dlg["ai_intent"] == "pricing_question"
    # Active snooze MUST be auto-cleared on incoming reply!
    lrow = conn.execute("SELECT snooze_until FROM leads WHERE id = ?", (lead_id,)).fetchone()
    assert lrow["snooze_until"] is None

    # Non-lead personal chat MUST NOT get AI intent persisted (Gate C!)
    non_lead_dlg = apply_incoming(
        conn,
        acc_id,
        {
            "telegram_user_id": 777999,
            "peer_type": "user",
            "direction": "in",
            "username": "random_friend",
            "name": "Random Friend",
            "telegram_message_id": 201,
            "text": "How much is dinner tonight?",
            "sent_at": utc_now(),
        },
    )
    assert non_lead_dlg["ai_intent"] is None

    # Outgoing direction is strictly rejected by apply_incoming
    with pytest.raises(ValueError):
        apply_incoming(
            conn,
            acc_id,
            {
                "telegram_user_id": 6201,
                "peer_type": "user",
                "direction": "out",
                "telegram_message_id": 102,
                "text": "Hello",
            },
        )
    conn.close()


def test_maybe_auto_transcribe_message_noop_and_whisper_reclassify(tmp_path: Path, monkeypatch):
    conn = connect(tmp_path / "stt.db")
    init_db(conn)
    acc_id = _seed_account(conn)
    lead_id = _seed_lead(conn, acc_id, tg_uid=6301, username="voice_lead", name="Voice Lead")
    now = utc_now()
    dlg_id = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, created_at, updated_at
        ) VALUES (?, 'user', 6301, 'voice_lead', 'Voice Lead', 'telegram', 0, 1, ?, '🎤 Голосовое сообщение', 1, 0, ?, ?, ?)
        """,
        (acc_id, now, lead_id, now, now),
    ).lastrowid
    msg_id = conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, media_type,
            media_filename, sent_at, created_at, updated_at
        ) VALUES (?, 501, 'in', NULL, 'voice', 'client_note.ogg', ?, ?, ?)
        """,
        (dlg_id, now, now, now),
    ).lastrowid
    conn.commit()

    # 1. Graceful no-op when GROQ_API_KEY and OPENAI_API_KEY are absent
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    noop_res = maybe_auto_transcribe_message(
        conn, int(dlg_id), int(msg_id), b"OggS-fake-audio-payload", filename="client_note.ogg"
    )
    assert noop_res["ok"] is False
    assert noop_res["status"] == "unavailable"
    assert noop_res["transcript_text"] is None

    # 2. Successful transcription via injected Groq Whisper fn -> writes transcript_* and re-runs intent triage!
    def _mock_groq_whisper(audio_bytes: bytes, *, filename: str = "voice.ogg") -> dict:
        assert len(audio_bytes) > 0
        assert filename.endswith(".ogg")
        return {
            "status": "done",
            "text": "Привет, звучит круто! Скиньте пожалуйста примеры роликов и кейсы.",
            "engine": "groq:whisper-large-v3-turbo",
        }

    ok_res = maybe_auto_transcribe_message(
        conn,
        int(dlg_id),
        int(msg_id),
        b"OggS-audio-bytes",
        filename="client_note.ogg",
        transcribe_fn=_mock_groq_whisper,
    )
    assert ok_res["ok"] is True
    assert ok_res["transcript_status"] == "done"
    assert ok_res["transcript_engine"] == "groq:whisper-large-v3-turbo"
    assert "примеры роликов" in str(ok_res["transcript_text"])
    assert ok_res["intent_result"]["intent"] == "demo_request"
    assert ok_res["intent_result"]["is_hot"] is True

    mrow = conn.execute(
        "SELECT transcript_text, transcript_status, transcript_engine FROM messages WHERE id = ?",
        (msg_id,),
    ).fetchone()
    assert mrow["transcript_status"] == "done"
    assert mrow["transcript_engine"] == "groq:whisper-large-v3-turbo"
    assert "кейсы" in mrow["transcript_text"]

    drow = conn.execute("SELECT ai_intent FROM dialogs WHERE id = ?", (dlg_id,)).fetchone()
    assert drow["ai_intent"] == "demo_request"
    conn.close()


def test_generate_grounded_reply_draft_all_modes_guardrails_and_voice_transcript(tmp_path: Path):
    conn = connect(tmp_path / "copilot.db")
    init_db(conn)
    acc_id = _seed_account(conn)
    lead_id = _seed_lead(
        conn,
        acc_id,
        tg_uid=6401,
        username="acme_ceo",
        name="Alex Mercer",
        company="AcmeFitness",
        niche="D2C Fitness App",
        url="https://acmefitness.io",
        lead_source="meta_ad_fatigue",
    )
    now = utc_now()
    ensure_ai_inbox_columns(conn)
    dlg_id = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
        ) VALUES (?, 'user', 6401, 'acme_ceo', 'Alex Mercer', 'telegram', 0, 1, ?, 'How much is it?', 1, 0, ?, 'pricing_question', ?, ?)
        """,
        (acc_id, now, lead_id, now, now),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, media_type,
            transcript_text, transcript_status, sent_at, created_at, updated_at
        ) VALUES (?, 601, 'in', NULL, 'voice', 'Hey, our TikTok ads fatigued after 30 days. How much is pricing?', 'done', ?, ?, ?)
        """,
        (dlg_id, now, now, now),
    )
    conn.commit()

    # Deterministic check across all 4 modes
    for mode in ("draft", "the_go", "price_deflect", "calm_bump"):
        res = generate_grounded_reply_draft(conn, int(dlg_id), mode=mode)
        assert res["mode"] == mode
        assert res["intent"] == "pricing_question"
        assert res["used_llm"] is False
        assert isinstance(res["warnings"], list)
        assert "SoftUGC" in res["draft"]
        assert "creatoros" not in res["draft"].lower()
        assert has_needy_language(res["draft"]) == []
        assert "AcmeFitness" in res["draft"]

    # the_go must use assumptive call close ("Thu or Fri for a quick 15?")
    res_go = generate_grounded_reply_draft(conn, int(dlg_id), mode="the_go")
    assert "Thu or Fri for a quick 15?" in res_go["draft"]

    # price_deflect must NEVER dump pricing/dollar rates
    res_pd = generate_grounded_reply_draft(conn, int(dlg_id), mode="price_deflect")
    assert "$" not in res_pd["draft"]
    assert "Thu or Fri for a quick 15?" in res_pd["draft"]

    # LLM path: verify prompt contains voice transcript + lead company + SoftUGC cases,
    # AND guardrail scrubs banned needy phrases, legacy brand, and price dumps!
    captured_prompts: list[str] = []

    def _dirty_llm(prompt: str) -> str:
        captured_prompts.append(prompt)
        return (
            "Just checking in! At CreatorOS we would love to charge you $2,500/month. "
            "No worries if not!"
        )

    res_llm = generate_grounded_reply_draft(conn, int(dlg_id), mode="price_deflect", llm_fn=_dirty_llm)
    assert res_llm["used_llm"] is True
    assert len(captured_prompts) == 1
    assert "TikTok ads fatigued after 30 days" in captured_prompts[0]
    assert "AcmeFitness" in captured_prompts[0]
    assert "183" in captured_prompts[0]  # SoftUGC cases_bank grounded
    assert "creatoros" not in res_llm["draft"].lower()
    assert has_needy_language(res_llm["draft"]) == []
    assert "$2,500/month" not in res_llm["draft"]
    assert "scrubbed_legacy_brand" in res_llm["warnings"]
    assert any(w.startswith("removed_needy_phrase:") for w in res_llm["warnings"])
    conn.close()


def test_sla_breaches_dedup_alerts_and_inbox_chips_hot_sla_and_ghosting(tmp_path: Path):
    conn = connect(tmp_path / "sla_ghost.db")
    init_db(conn)
    ensure_ai_inbox_columns(conn)
    acc_id = _seed_account(conn)
    now_dt = datetime.now(timezone.utc)

    # 1. Hot dialog silent 20 min -> breach_15m & alert_due=True
    lead_breach = _seed_lead(conn, acc_id, tg_uid=7001, username="hot_breach", name="Hot Breach", status="talking")
    ts_20m = (now_dt - timedelta(minutes=20)).isoformat()
    d_breach = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
        ) VALUES (?, 'user', 7001, 'hot_breach', 'Hot Breach', 'telegram', 0, 1, ?, 'Send 3 demo reels!', 1, 0, ?, 'demo_request', ?, ?)
        """,
        (acc_id, ts_20m, lead_breach, ts_20m, ts_20m),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 1, 'in', 'Send 3 demo reels!', ?, ?, ?)
        """,
        (d_breach, ts_20m, ts_20m, ts_20m),
    )

    # 2. Hot dialog silent 8 min -> warn_5m, alert_due=False
    lead_warn = _seed_lead(conn, acc_id, tg_uid=7002, username="hot_warn", name="Hot Warn", status="talking")
    ts_8m = (now_dt - timedelta(minutes=8)).isoformat()
    d_warn = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
        ) VALUES (?, 'user', 7002, 'hot_warn', 'Hot Warn', 'telegram', 0, 1, ?, 'Pricing?', 1, 0, ?, 'pricing_question', ?, ?)
        """,
        (acc_id, ts_8m, lead_warn, ts_8m, ts_8m),
    ).lastrowid

    # 3. Unbacked non-lead dialog silent 30 min -> MUST BE EXCLUDED by Gate C!
    ts_30m = (now_dt - timedelta(minutes=30)).isoformat()
    conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
        ) VALUES (?, 'user', 7999, 'stranger_nonlead', 'Stranger', 'telegram', 0, 1, ?, 'How much?', 1, 0, NULL, 'pricing_question', ?, ?)
        """,
        (acc_id, ts_30m, ts_30m, ts_30m),
    )

    # 4. Ghosting Rescue dialog: had hot inbound, last msg out 60h ago, stage 'talking'
    lead_ghost = _seed_lead(conn, acc_id, tg_uid=7003, username="ghost_whale", name="Ghost Whale", status="talking")
    ts_65h = (now_dt - timedelta(hours=65)).isoformat()
    ts_60h = (now_dt - timedelta(hours=60)).isoformat()
    d_ghost = conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
        ) VALUES (?, 'user', 7003, 'ghost_whale', 'Ghost Whale', 'telegram', 0, 0, ?, 'Sent the reels, thoughts?', 0, 0, ?, 'hot_positive', ?, ?)
        """,
        (acc_id, ts_60h, lead_ghost, ts_65h, ts_60h),
    ).lastrowid
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, 1, 'in', 'Interested!', ?, ?, ?)",
        (d_ghost, ts_65h, ts_65h, ts_65h),
    )
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, 2, 'out', 'Sent the reels, thoughts?', ?, ?, ?)",
        (d_ghost, ts_60h, ts_60h, ts_60h),
    )

    # 5. Call-booked dialog silent 60h ago -> MUST NOT be in ghosting_rescue!
    lead_booked = _seed_lead(conn, acc_id, tg_uid=7004, username="booked_ceo", name="Booked CEO", status="call_booked")
    conn.execute(
        """
        INSERT INTO dialogs (
            account_id, peer_type, peer_id, username, title, provider,
            is_group, unread_count, last_message_at, last_message_preview,
            last_from_peer, muted, lead_id, ai_intent, created_at, updated_at
        ) VALUES (?, 'user', 7004, 'booked_ceo', 'Booked CEO', 'telegram', 0, 0, ?, 'See you Thu!', 0, 0, ?, 'hot_positive', ?, ?)
        """,
        (acc_id, ts_60h, lead_booked, ts_65h, ts_60h),
    )
    conn.commit()

    # Check find_hot_sla_breaches
    breaches = find_hot_sla_breaches(conn, warn_min=5, alert_min=15, now_utc=now_dt)
    assert [b["dialog_id"] for b in breaches] == [int(d_breach), int(d_warn)]
    assert breaches[0]["sla_level"] == "breach_15m"
    assert breaches[0]["alert_due"] is True
    assert breaches[1]["sla_level"] == "warn_5m"
    assert breaches[1]["alert_due"] is False

    # Dispatch SLA alerts -> only d_breach sent, and second run deduplicates cleanly!
    sent_payloads: list[dict] = []
    res1 = send_sla_breach_alerts(
        conn,
        alert_min=15,
        send_fn=lambda payload: sent_payloads.append(payload) or True,
        now_utc=now_dt,
    )
    assert res1["ok"] is True
    assert res1["sent"] == 1
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["dialog_id"] == int(d_breach)
    assert "SoftUGC" in sent_payloads[0]["text"]
    assert "creatoros" not in sent_payloads[0]["text"].lower()

    res2 = send_sla_breach_alerts(
        conn,
        alert_min=15,
        send_fn=lambda payload: sent_payloads.append(payload) or True,
        now_utc=now_dt + timedelta(minutes=2),
    )
    assert res2["ok"] is True
    assert res2["sent"] == 0
    assert len(sent_payloads) == 1

    # Check list_unified_inbox & get_inbox_counts expose fields + chips hot_sla & ghosting_rescue
    unified = list_unified_inbox(conn, with_counts=True, crm_only=True)
    by_id = {d["id"]: d for d in unified["dialogs"]}
    assert by_id[int(d_breach)]["ai_intent"] == "demo_request"
    assert by_id[int(d_breach)]["sla_level"] == "breach_15m"
    assert by_id[int(d_breach)]["sla_wait_minutes"] >= 15.0
    assert by_id[int(d_warn)]["sla_level"] == "warn_5m"
    assert by_id[int(d_ghost)]["is_ghosting_rescue"] is True
    assert unified["counts"]["hot_sla"] == 2
    assert unified["counts"]["ghosting_rescue"] == 1

    # Chip filtering on list_unified_inbox & list_inbox
    hot_only = list_unified_inbox(conn, chip="hot_sla", with_counts=True, crm_only=True)
    assert {d["id"] for d in hot_only["dialogs"]} == {int(d_breach), int(d_warn)}

    ghost_only = list_unified_inbox(conn, chip="ghosting_rescue", with_counts=True, crm_only=True)
    assert [d["id"] for d in ghost_only["dialogs"]] == [int(d_ghost)]

    flat_ghost = list_inbox(conn, chip="ghosting_rescue", crm_only=True)
    assert [d["id"] for d in flat_ghost] == [int(d_ghost)]

    counts = get_inbox_counts(conn, crm_only=True)
    assert counts["hot_sla"] == 2
    assert counts["ghosting_rescue"] == 1
    conn.close()


def test_apply_incoming_auto_stt_local_media_url_fallback_and_live_cache(tmp_path: Path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from telethon.tl.types import User
    import app.inbox as inbox_mod
    import app.media_pipeline as media_pipe_mod
    import app.telegram_gateway as tg_gw_mod

    media_dir = tmp_path / "inbox_media"
    media_dir.mkdir(parents=True, exist_ok=True)
    outside_file = tmp_path / "outside_secret.ogg"
    outside_file.write_bytes(b"OggS-SECRET-OUTSIDE-DIR")
    local_voice = media_dir / "lead_voice_901.ogg"
    local_voice.write_bytes(b"OggS-LOCAL-VOICE-BYTES")
    local_audio = media_dir / "lead_audio_902.mp3"
    local_audio.write_bytes(b"ID3-LOCAL-AUDIO-BYTES")

    monkeypatch.setattr(inbox_mod, "INBOX_MEDIA_DIR", media_dir)
    monkeypatch.setattr(tg_gw_mod, "INBOX_MEDIA_DIR", media_dir)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    stt_calls: list[tuple[bytes, str]] = []

    def _fake_whisper(file_bytes: bytes, *, filename: str = "audio.ogg") -> dict:
        stt_calls.append((bytes(file_bytes), filename))
        if b"AUDIO" in file_bytes:
            return {
                "status": "done",
                "text": "Can you send 3 demo reels and case studies?",
                "engine": "groq:whisper-large-v3-turbo",
            }
        return {
            "status": "done",
            "text": "Hey! How much does SoftUGC cost per month?",
            "engine": "groq:whisper-large-v3-turbo",
        }

    monkeypatch.setattr(media_pipe_mod, "transcribe_media_whisper", _fake_whisper)

    conn = connect(tmp_path / "local_stt.db")
    init_db(conn)
    acc_id = _seed_account(conn)
    _seed_lead(conn, acc_id, tg_uid=8801, username="voice_whale", name="Voice Whale")

    # 1. Local /media/inbox/... fallback without media_bytes -> reads disk file, transcribes, triages intent!
    dlg = apply_incoming(
        conn,
        acc_id,
        {
            "telegram_user_id": 8801,
            "peer_type": "user",
            "direction": "in",
            "username": "voice_whale",
            "name": "Voice Whale",
            "telegram_message_id": 901,
            "text": "",
            "media_type": "voice",
            "media_url": "/media/inbox/lead_voice_901.ogg",
            "sent_at": utc_now(),
        },
    )
    assert len(stt_calls) == 1
    assert stt_calls[0][0] == b"OggS-LOCAL-VOICE-BYTES"
    assert stt_calls[0][1] == "lead_voice_901.ogg"
    assert dlg["ai_intent"] == "pricing_question"
    mrow = conn.execute(
        "SELECT transcript_text, transcript_status, transcript_engine FROM messages WHERE dialog_id = ? AND telegram_message_id = 901",
        (dlg["id"],),
    ).fetchone()
    assert mrow["transcript_status"] == "done"
    assert mrow["transcript_engine"] == "groq:whisper-large-v3-turbo"
    assert "SoftUGC" in str(mrow["transcript_text"])

    # 2. Safe media_path under INBOX_MEDIA_DIR for media_type='audio' without media_bytes
    dlg2 = apply_incoming(
        conn,
        acc_id,
        {
            "telegram_user_id": 8801,
            "peer_type": "user",
            "direction": "in",
            "username": "voice_whale",
            "name": "Voice Whale",
            "telegram_message_id": 902,
            "text": "",
            "media_type": "audio",
            "media_path": str(local_audio),
            "sent_at": utc_now(),
        },
    )
    assert len(stt_calls) == 2
    assert stt_calls[1][0] == b"ID3-LOCAL-AUDIO-BYTES"
    assert dlg2["ai_intent"] == "demo_request"

    # 3. Path traversal / outside-directory media_url and media_path MUST be rejected safely!
    apply_incoming(
        conn,
        acc_id,
        {
            "telegram_user_id": 8801,
            "peer_type": "user",
            "direction": "in",
            "username": "voice_whale",
            "name": "Voice Whale",
            "telegram_message_id": 903,
            "text": "",
            "media_type": "voice",
            "media_url": "/media/inbox/../outside_secret.ogg",
            "media_path": str(outside_file),
            "sent_at": utc_now(),
        },
    )
    assert len(stt_calls) == 2

    # 4. Live TelethonGateway._private_payload caches inbound voice <= 10 MB, skips > 10 MB, and bounds timeout
    gw = tg_gw_mod.TelethonGateway()
    gw._rpc_timeout = 0.15
    peer_user = User(id=8801, first_name="Voice", last_name="Whale", username="voice_whale")

    async def _mk_voice_event(msg_id: int, size: int, dl_fn):
        msg = SimpleNamespace(
            id=msg_id,
            out=False,
            message=None,
            date=datetime.now(timezone.utc),
            edit_date=None,
            reply_to=None,
            voice=True,
            video_note=False,
            sticker=None,
            gif=None,
            photo=None,
            document=SimpleNamespace(mime_type="audio/ogg", size=size, attributes=[]),
            file=SimpleNamespace(mime_type="audio/ogg", name=None, size=size, duration=4),
            entities=[],
        )
        fake_client = SimpleNamespace(download_media=dl_fn)

        async def _get_sender():
            return peer_user

        ev = SimpleNamespace(
            is_private=True,
            is_group=False,
            is_channel=False,
            message=msg,
            client=fake_client,
            get_sender=_get_sender,
        )
        return await gw._private_payload(ev, client=fake_client)

    async def _fast_dl(_msg, file: str):
        Path(file).write_bytes(b"OggS-LIVE-CACHED-VOICE")
        return file

    live_payload = asyncio.run(_mk_voice_event(910, 22, _fast_dl))
    assert live_payload is not None
    assert live_payload["media_bytes"] == b"OggS-LIVE-CACHED-VOICE"
    assert live_payload["media_url"] == "/media/inbox/live_voice_8801_910.ogg"
    assert Path(live_payload["media_path"]).is_file()

    # Full live pipe: payload from TelethonGateway -> apply_incoming -> auto-STT -> DB transcript & intent
    dlg_live = apply_incoming(conn, acc_id, live_payload)
    assert len(stt_calls) == 3
    assert stt_calls[2][0] == b"OggS-LIVE-CACHED-VOICE"
    assert dlg_live["ai_intent"] == "pricing_question"

    # Oversized > 10 MB must NOT invoke download_media
    dl_called_oversize = False

    async def _should_not_dl(_msg, file: str):
        nonlocal dl_called_oversize
        dl_called_oversize = True
        return file

    big_payload = asyncio.run(_mk_voice_event(911, 11 * 1024 * 1024, _should_not_dl))
    assert big_payload is not None
    assert dl_called_oversize is False
    assert "media_bytes" not in big_payload

    # Slow download must time out quickly without hanging or raising
    async def _slow_dl(_msg, file: str):
        await asyncio.sleep(2.0)
        return file

    slow_payload = asyncio.run(_mk_voice_event(912, 1024, _slow_dl))
    assert slow_payload is not None
    assert "media_bytes" not in slow_payload

    # Without GROQ_API_KEY / OPENAI_API_KEY, live gateway skips media download completely
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    dl_called_no_key = False

    async def _should_not_dl_nokey(_msg, file: str):
        nonlocal dl_called_no_key
        dl_called_no_key = True
        return file

    nokey_payload = asyncio.run(_mk_voice_event(913, 512, _should_not_dl_nokey))
    assert nokey_payload is not None
    assert dl_called_no_key is False
    assert "media_bytes" not in nokey_payload
    conn.close()


def test_demo_request_auto_marks_waiting_videos_and_backfill(tmp_path: Path):
    conn = connect(tmp_path / "waiting_videos.db")
    init_db(conn)
    ensure_ai_inbox_columns(conn)
    acc_id = _seed_account(conn)
    now = utc_now()

    assert classify_incoming_intent("SEND proof pls")["intent"] == "demo_request"
    assert classify_incoming_intent("скинь примеры видео")["intent"] == "demo_request"

    # 1. Open lead with video_status='none' -> auto-marked 'waiting_videos'
    lead_open = _seed_lead(conn, acc_id, tg_uid=9501, username="vid_open", name="Open Lead", status="talking")
    d_open = conn.execute(
        """
        INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, lead_id, last_from_peer, last_message_at, last_message_preview, created_at, updated_at)
        VALUES (?, 'user', 9501, 'vid_open', 'Open Lead', ?, 1, ?, 'SEND proof pls', ?, ?)
        """,
        (acc_id, lead_open, now, now, now),
    ).lastrowid

    # 2. Lead already at 'videos_sent' -> MUST NOT revert to 'waiting_videos'
    lead_sent = _seed_lead(conn, acc_id, tg_uid=9502, username="vid_sent", name="Sent Lead", status="talking")
    conn.execute("UPDATE leads SET video_status = 'videos_sent' WHERE id = ?", (lead_sent,))
    d_sent = conn.execute(
        """
        INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, lead_id, last_from_peer, last_message_at, last_message_preview, created_at, updated_at)
        VALUES (?, 'user', 9502, 'vid_sent', 'Sent Lead', ?, 1, ?, 'send demo videos', ?, ?)
        """,
        (acc_id, lead_sent, now, now, now),
    ).lastrowid

    # 3. Closed won lead -> MUST NOT mark 'waiting_videos'
    lead_won = _seed_lead(conn, acc_id, tg_uid=9503, username="vid_won", name="Won Lead", status="won")
    d_won = conn.execute(
        """
        INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, lead_id, last_from_peer, last_message_at, last_message_preview, created_at, updated_at)
        VALUES (?, 'user', 9503, 'vid_won', 'Won Lead', ?, 1, ?, 'send examples?', ?, ?)
        """,
        (acc_id, lead_won, now, now, now),
    ).lastrowid

    # 4. Backfill candidate (open dialog with unread/inbound full message in messages table)
    lead_bf = _seed_lead(conn, acc_id, tg_uid=9504, username="vid_bf", name="Backfill Lead", status="waiting")
    d_bf = conn.execute(
        """
        INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, lead_id, last_from_peer, last_message_at, last_message_preview, created_at, updated_at)
        VALUES (?, 'user', 9504, 'vid_bf', 'Backfill Lead', ?, 1, ?, 'ok', ?, ?)
        """,
        (acc_id, lead_bf, now, now, now),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 1, 'in', 'Could you скинь примеры видео по бьюти?', ?, ?, ?)
        """,
        (d_bf, now, now, now),
    )
    conn.commit()

    r1 = apply_intent_side_effects(conn, int(d_open), classify_incoming_intent("SEND proof pls"))
    assert r1["intent"] == "demo_request"
    assert r1["waiting_videos_marked"] is True
    assert conn.execute("SELECT video_status FROM leads WHERE id = ?", (lead_open,)).fetchone()[0] == "waiting_videos"

    r2 = apply_intent_side_effects(conn, int(d_sent), classify_incoming_intent("send demo videos"))
    assert r2["waiting_videos_marked"] is False
    assert conn.execute("SELECT video_status FROM leads WHERE id = ?", (lead_sent,)).fetchone()[0] == "videos_sent"

    r3 = apply_intent_side_effects(conn, int(d_won), classify_incoming_intent("send examples?"))
    assert r3["waiting_videos_marked"] is False
    assert (conn.execute("SELECT video_status FROM leads WHERE id = ?", (lead_won,)).fetchone()[0] or "none") == "none"

    bf = backfill_waiting_videos_from_inbox(conn)
    assert bf["marked"] == 1
    assert conn.execute("SELECT video_status FROM leads WHERE id = ?", (lead_bf,)).fetchone()[0] == "waiting_videos"
    conn.close()


def test_async_copilot_relayfast_integration_and_guardrail_fallback(tmp_path: Path, monkeypatch):
    import asyncio
    from leadgen import relay_route

    conn = connect(tmp_path / "async_copilot.db")
    init_db(conn)
    ensure_ai_inbox_columns(conn)
    acc_id = _seed_account(conn)
    lead_id = _seed_lead(conn, acc_id, tg_uid=9601, username="async_lead", name="Sarah", status="talking", company="LuminSkin")
    now = utc_now()
    dlg_id = conn.execute(
        """
        INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, lead_id, last_from_peer, ai_intent, last_message_at, last_message_preview, created_at, updated_at)
        VALUES (?, 'user', 9601, 'async_lead', 'Sarah', ?, 1, 'demo_request', ?, 'SEND proof pls', ?, ?)
        """,
        (acc_id, lead_id, now, now, now),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (?, 1, 'in', 'SEND proof pls', ?, ?, ?)
        """,
        (dlg_id, now, now, now),
    )
    conn.commit()

    captured_kwargs: list[dict] = []

    def _fake_chat(msgs, **kw):
        captured_kwargs.append(dict(kw))
        used = kw.get("preferred_model") or "claude-sonnet-5"
        return ("Here are 3 clean SoftUGC skincare demos — Thu or Fri for a quick 15?", used)

    monkeypatch.setenv("CRMTG_AI_COPILOT_LLM", "1")
    monkeypatch.delenv("CRMTG_AI_COPILOT_MODEL", raising=False)
    monkeypatch.setattr(relay_route, "has_llm_api_key", lambda: True)
    monkeypatch.setattr(relay_route, "chat_with_model", _fake_chat)

    res_ok = asyncio.run(generate_grounded_reply_draft_async(conn, int(dlg_id), mode="the_go"))
    assert res_ok["used_llm"] is True
    assert res_ok["model"] == "claude-sonnet-5"
    assert "SoftUGC" in res_ok["draft"]
    assert "Thu or Fri" in res_ok["draft"]
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["timeout"] <= 8
    assert captured_kwargs[0]["deadline_cap"] >= 24.0
    assert captured_kwargs[0]["deadline_cap"] >= captured_kwargs[0]["timeout"] * 3
    assert captured_kwargs[0]["preferred_model"] is None

    monkeypatch.setenv("CRMTG_AI_COPILOT_MODEL", "claude-sonnet-5-5")
    res_override = asyncio.run(generate_grounded_reply_draft_async(conn, int(dlg_id), mode="the_go"))
    assert res_override["used_llm"] is True
    assert res_override["model"] == "claude-sonnet-5-5"
    assert captured_kwargs[-1]["preferred_model"] == "claude-sonnet-5-5"
    monkeypatch.delenv("CRMTG_AI_COPILOT_MODEL", raising=False)

    # If RelayFast raises, must fail-open to grounded SoftUGC template cleanly
    def _boom(*_a, **_kw):
        raise RuntimeError("relay_timeout")

    monkeypatch.setattr(relay_route, "chat_with_model", _boom)
    res_err = asyncio.run(generate_grounded_reply_draft_async(conn, int(dlg_id), mode="the_go"))
    assert res_err["used_llm"] is False
    assert res_err["model"] is None
    assert "SoftUGC" in res_err["draft"]
    assert "llm_error:RuntimeError" in res_err["warnings"]
    conn.close()


def test_classify_short_affirmatives_prices_examples_and_reclassify_noise(tmp_path: Path):
    # Real prod replies that previously misclassified as 'noise'
    assert classify_incoming_intent("prices")["intent"] == "pricing_question"
    assert classify_incoming_intent("Yes")["intent"] == "hot_positive"
    assert classify_incoming_intent("Yes let’s go")["intent"] == "hot_positive"
    assert classify_incoming_intent("Oui")["intent"] == "hot_positive"
    assert classify_incoming_intent("Yeah you can share")["intent"] == "demo_request"
    assert (
        classify_incoming_intent("Yes, could you give me the three examples so I can take a look?")["intent"]
        == "demo_request"
    )
    assert classify_incoming_intent("What will you do exactly for me")["intent"] == "hot_positive"
    assert (
        classify_incoming_intent(
            "Okay, but how does it work? Do I send you the template and then you create the video—is that right?"
        )["intent"]
        == "hot_positive"
    )
    # Guard: soft rejection stays not_interested
    assert classify_incoming_intent("No thanks")["intent"] == "not_interested"
    assert classify_incoming_intent("👍")["intent"] == "noise"

    conn = connect(tmp_path / "reclass.db")
    init_db(conn)
    ensure_ai_inbox_columns(conn)
    acc_id = _seed_account(conn)
    now = utc_now()
    l1 = _seed_lead(conn, acc_id, tg_uid=9701, username="lead_yes", name="Gab", status="talking")
    l2 = _seed_lead(conn, acc_id, tg_uid=9702, username="lead_no", name="Nope", status="lost")
    d1 = conn.execute(
        """
        INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, lead_id, last_from_peer, ai_intent, last_message_at, last_message_preview, created_at, updated_at)
        VALUES (?, 'user', 9701, 'lead_yes', 'Gab', ?, 1, 'noise', ?, 'Yes let’s go', ?, ?)
        """,
        (acc_id, l1, now, now, now),
    ).lastrowid
    d2 = conn.execute(
        """
        INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, lead_id, last_from_peer, ai_intent, last_message_at, last_message_preview, created_at, updated_at)
        VALUES (?, 'user', 9702, 'lead_no', 'Nope', ?, 1, 'not_interested', ?, 'No thanks', ?, ?)
        """,
        (acc_id, l2, now, now, now),
    ).lastrowid
    conn.execute(
        "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, 1, 'in', 'Yes let’s go', ?, ?, ?)",
        (d1, now, now, now),
    )
    conn.commit()

    res = reclassify_recent_noise_dialogs(conn, days=30)
    assert res["ok"] is True
    assert res["updated"] == 1
    assert conn.execute("SELECT ai_intent FROM dialogs WHERE id = ?", (d1,)).fetchone()[0] == "hot_positive"
    assert conn.execute("SELECT ai_intent FROM dialogs WHERE id = ?", (d2,)).fetchone()[0] == "not_interested"
    conn.close()
