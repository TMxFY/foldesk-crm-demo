from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sys

import pytest

_WORKTREE_ROOT = str(Path(__file__).resolve().parents[1])
if _WORKTREE_ROOT not in sys.path:
    sys.path.insert(0, _WORKTREE_ROOT)

from app.db import connect, init_db, utc_now, utc_today
from app.funnel_analytics import (
    _two_proportion_z_test,
    compute_rp100_and_source_weights,
    compute_stratified_ab_report,
    ensure_funnel_columns,
    get_source_roi_weights,
    record_calcom_booking,
)
from leadgen.outreach_copy import (
    ANTI_NEEDY_BANNED_PATTERNS,
    EGOBREAK_STEP3_TEXT,
    VLAD_STEP3_IMAGE_URL,
    VLAD_STEP3_TEXT,
    WHALE_PITCH_TEXT,
    build_egobreak_whale_sequence,
    build_outreach_sequence,
    check_copy_language,
    has_needy_language,
    resolve_copy_profile,
)

LEGACY_FORBIDDEN = "Creator" + "OS"


def _make_conn(tmp_path: Path):
    conn = connect(tmp_path / "wave_c_copy_ab_rp100.db")
    init_db(conn)
    ensure_funnel_columns(conn)
    return conn


def _seed_account(conn, phone: str, session_path: str, tg_id: int) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id, telegram_username,
            telegram_name, daily_limit, health, provider, created_at, updated_at
        ) VALUES (?, ?, 'connected', ?, ?, ?, 40, 'active', 'telegram', ?, ?)
        """,
        (phone, session_path, tg_id, f"op_{tg_id}", f"Op {tg_id}", now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_campaign(conn, account_ids: list[int], name: str = "Whales EN — TG") -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO campaigns (
            name, account_id, account_ids_json, daily_limit, status,
            segment, language, copy_profile, created_at, updated_at
        ) VALUES (?, ?, ?, 50, 'running', 'whale', 'en', 'whale_mass', ?, ?)
        """,
        (name, account_ids[0], json.dumps(account_ids), now, now),
    )
    cid = int(cur.lastrowid)
    conn.execute(
        """
        INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at)
        VALUES (?, 1, 0, '{step1_text}', ?)
        """,
        (cid, now),
    )
    conn.commit()
    return cid


# ---------------------------------------------------------------------------
# 1. Anti-Needy Guardrail & @Dre_Ghost_ Variant B Copy Tests
# ---------------------------------------------------------------------------


def test_anti_needy_patterns_and_has_needy_language() -> None:
    for required in (
        "just checking in",
        "would love to hop on",
        "no worries if not",
        "is there any chance",
        "doing me dirty",
    ):
        assert required in ANTI_NEEDY_BANNED_PATTERNS

    hits = has_needy_language(
        "Hey! Just checking in — would love to hop on a quick 15m call, no worries if not!"
    )
    assert hits == ["just checking in", "would love to hop on", "no worries if not"]

    assert has_needy_language("Is there any chance you saw this?") == ["is there any chance"]
    assert has_needy_language(VLAD_STEP3_TEXT) == ["doing me dirty"]
    assert has_needy_language("Would love to share ideas") == ["would love to"]
    assert has_needy_language("  JUST\n  checking   in  ") == ["just checking in"]

    # Peer-to-peer & takeaway lines must be 100% clean
    assert has_needy_language(EGOBREAK_STEP3_TEXT) == []
    assert (
        has_needy_language(
            "Noticed Acme has been running the same ad for 28 days. "
            "Most founders at your scale tell me creative speed is the bottleneck — is that where you're hitting it, or something else?"
        )
        == []
    )


def test_build_egobreak_whale_sequence_creative_fatigue_and_cadence() -> None:
    lead = {
        "name": "Marcus Vance",
        "company": "VelvetGlow",
        "category": "D2C Beauty",
        "source": "meta_ads",
        "creative_fatigue_days": 34,
        "their_angle": "Shopify Plus skincare brand",
    }
    seq = build_egobreak_whale_sequence(lead)

    assert seq.copy_profile == "whale_egobreak"
    assert seq.variant_key == "B"
    assert seq.language == "en"
    assert seq.provider == "telegram"
    assert seq.prewarm_story is True
    assert seq.voice_followup is False
    assert seq.step3_image_url is None

    # Step ordering invariant: Step 1 strictly before follow-ups, NO cold video circles or voice notes
    assert [s.step_order for s in seq.steps] == [1, 2, 3]
    assert seq.steps[0].delay_hours == 0
    assert seq.steps[1].delay_hours == 48
    assert seq.steps[2].delay_hours == 72
    assert all(s.send_as_video_note is False for s in seq.steps)
    assert all(s.send_as_voice is False for s in seq.steps)

    # Step 1: Zero-Pitch Ego Break citing 34 days fatigue, NO SoftUGC pitch, NO vanity numbers
    s1 = seq.step1_text
    s1_low = s1.lower()
    assert "Hey Marcus," in s1
    assert "VelvetGlow" in s1
    assert "34 days" in s1_low
    assert "most founders at your scale tell me" in s1_low
    assert "is that where you're hitting it, or something else?" in s1_low
    assert "softugc" not in s1_low
    assert "183.5" not in s1_low
    assert "1 500" not in s1_low and "1,500" not in s1_low
    assert "revshare" not in s1_low and "cpa" not in s1_low
    assert LEGACY_FORBIDDEN.lower() not in s1_low
    assert has_needy_language(s1) == []
    assert check_copy_language(s1, "en")[0] is True

    # Step 2: Day 2/3 calm 1-line text-only follow-up (NO fake voice note, NO AI character, NO em/en/double dashes)
    s2 = seq.step2_text
    assert "\n" not in s2
    assert "softugc" in s2.lower()
    assert "owned account network" in s2.lower()
    assert "ai character" not in s2.lower() and "ai brand character" not in s2.lower()
    assert "voice note" not in s2.lower()
    assert "—" not in s2 and "–" not in s2 and "--" not in s2
    assert "—" not in seq.step1_text and "–" not in seq.step1_text and "--" not in seq.step1_text
    assert "—" not in seq.step3_text and "–" not in seq.step3_text and "--" not in seq.step3_text
    assert has_needy_language(s2) == []
    assert check_copy_language(s2, "en")[0] is True
    assert seq.steps[1].send_as_voice is False
    assert seq.steps[1].send_as_video_note is False
    assert seq.steps[1].voice_script_hint == ""

    # Step 3: Anti-Needy Takeaway, zero meme image
    assert seq.step3_text == "If scaling short-form isn't a focus right now I'll leave it."
    assert seq.steps[2].image_url is None
    assert seq.steps[2].send_as_voice is False
    assert has_needy_language(seq.step3_text) == []

    # Serialization check
    d = seq.to_dict()
    assert d["variant_key"] == "B"
    assert d["prewarm_story"] is True
    assert d["voice_followup"] is False
    assert d["send_as_video_note"] is False
    assert d["steps"][1]["send_as_voice"] is False
    assert d["steps"][1]["send_as_video_note"] is False
    assert d["steps"][1]["voice_script_hint"] == ""


def test_egobreak_priority_pain_snippet_and_vertical_fallbacks() -> None:
    # Nested extra creative_fatigue_days >= 21 also triggers fatigue angle
    seq_nested = build_egobreak_whale_sequence(
        {
            "company": "HydraFuel",
            "extra": {"creative_fatigue_days": 21},
            "pain_signal_snippet": "hiring 2 UGC creators ASAP",
        }
    )
    assert "21 days" in seq_nested.step1_text

    # Below 21 days falls through to pain_signal_snippet
    seq_pain = build_egobreak_whale_sequence(
        {
            "company": "PulseHabit",
            "category": "Mobile App",
            "creative_fatigue_days": 14,
            "pain_signal_snippet": "burning through ad creatives every week with rising CPI",
        }
    )
    assert "14 days" not in seq_pain.step1_text
    assert "burning through ad creatives every week with rising CPI" in seq_pain.step1_text
    assert "softugc" not in seq_pain.step1_text.lower()
    assert has_needy_language(seq_pain.step1_text) == []

    # Vertical fallback (Crypto/Web3 DEXScreener)
    seq_web3 = build_egobreak_whale_sequence(
        {
            "company": "HyperSwap",
            "category": "Crypto / Web3",
            "source": "dexscreener_boosts",
        }
    )
    assert "HyperSwap" in seq_web3.step1_text
    assert "crypto-native" in seq_web3.step1_text.lower()
    assert "softugc" not in seq_web3.step1_text.lower()
    assert has_needy_language(seq_web3.step1_text) == []

    # WhatsApp Variant B disables TG story prewarm & voice-note bubble reference while staying anti-needy
    seq_wa = build_egobreak_whale_sequence(
        {"company": "HyperSwap", "category": "Crypto / Web3"},
        provider="whatsapp",
    )
    assert seq_wa.provider == "whatsapp"
    assert seq_wa.prewarm_story is False
    assert seq_wa.voice_followup is False
    assert seq_wa.steps[1].send_as_voice is False
    assert seq_wa.steps[1].send_as_video_note is False
    assert "voice note above" not in seq_wa.step2_text.lower()
    assert seq_wa.step3_text == EGOBREAK_STEP3_TEXT
    assert seq_wa.step3_image_url is None


def test_egobreak_blocks_needy_overrides_and_keeps_whale_mass_intact() -> None:
    assert resolve_copy_profile("whale_egobreak") == "whale_egobreak"
    assert resolve_copy_profile("dre_ghost") == "whale_egobreak"
    assert resolve_copy_profile("whale_mass") == "whale_mass"

    # Custom override injecting needy language into Variant B MUST be rejected
    with pytest.raises(ValueError, match="Anti-needy guardrail"):
        build_egobreak_whale_sequence(
            {"company": "Acme"},
            custom_step_templates={"step3": "Just checking in, no worries if not!"},
        )
    with pytest.raises(ValueError, match="Anti-needy guardrail"):
        build_egobreak_whale_sequence(
            {"company": "Acme"},
            custom_step_templates={"step3": VLAD_STEP3_TEXT},
        )

    # Variant A (whale_mass) uses proven owned-account-network SoftUGC pitch (zero AI character, zero em/en/double dashes)
    seq_a = build_outreach_sequence(
        {"company": "Kalshi", "category": "Fintech", "segment": "whale"},
        copy_profile="whale_mass",
        provider="telegram",
    )
    assert seq_a.copy_profile == "whale_mass"
    assert seq_a.variant_key == "A"
    assert WHALE_PITCH_TEXT in seq_a.step1_text
    assert "owned account network" in seq_a.step1_text
    assert "ai character" not in seq_a.step1_text.lower()
    assert "—" not in seq_a.step1_text and "–" not in seq_a.step1_text and "--" not in seq_a.step1_text
    assert "—" not in seq_a.step2_text and "–" not in seq_a.step2_text and "--" not in seq_a.step2_text
    assert seq_a.step3_text == VLAD_STEP3_TEXT
    assert seq_a.step3_image_url == VLAD_STEP3_IMAGE_URL
    assert seq_a.prewarm_story is True
    assert seq_a.voice_followup is False
    assert all(not s.send_as_voice for s in seq_a.steps)
    assert all(not s.send_as_video_note for s in seq_a.steps)

    # Explicit variant_key="B" on whale_mass cleanly routes to whale_egobreak
    seq_b = build_outreach_sequence(
        {"company": "Kalshi", "category": "Fintech", "segment": "whale"},
        copy_profile="whale_mass",
        variant_key="B",
    )
    assert seq_b.copy_profile == "whale_egobreak"
    assert seq_b.variant_key == "B"
    assert "softugc" not in seq_b.step1_text.lower()
    assert seq_b.step3_image_url is None


# ---------------------------------------------------------------------------
# 2. Stratified A/B Stats (Pure Stdlib math.erfc Z-Test + Balance Check)
# ---------------------------------------------------------------------------


def _seed_ab_recipients(
    conn,
    camp_id: int,
    *,
    specs: list[tuple[int, str, bool, bool, str | None, str | None]],
) -> None:
    """
    specs items: (account_id, variant_key, is_read, has_reply, inbound_text, ai_intent)
    """
    now = utc_now()
    later = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S")
    # Ensure ai_intent column exists on dialogs when any spec sets it
    dlg_cols = {r[1] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()}
    if any(sp[5] is not None for sp in specs) and "ai_intent" not in dlg_cols:
        conn.execute("ALTER TABLE dialogs ADD COLUMN ai_intent TEXT")

    base_id = 100000 + int(conn.execute("SELECT COUNT(*) FROM campaign_recipients").fetchone()[0])
    for idx, (acc_id, vkey, is_read, has_reply, inbound_text, ai_intent) in enumerate(specs, start=1):
        tg_id = base_id + idx
        uname = f"lead_{vkey.lower()}_{tg_id}"
        lead_id = int(
            conn.execute(
                """
                INSERT INTO leads (
                    account_id, telegram_user_id, username, name, company,
                    lead_source, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'meta_ads', 'new', ?, ?)
                """,
                (acc_id, tg_id, uname, f"Founder {idx}", f"Co{idx}", now, now),
            ).lastrowid
        )
        rec_status = "replied" if has_reply else "in_progress"
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id, sent_account_id,
                telegram_user_id, username, company, step1_text, variant_key,
                read_at, current_step, status, last_sent_at, added_date,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (
                camp_id,
                lead_id,
                acc_id,
                acc_id,
                tg_id,
                uname,
                f"Co{idx}",
                "Variant text",
                vkey,
                now if is_read else None,
                rec_status,
                now,
                utc_today(),
                now,
                now,
            ),
        )
        if has_reply or ai_intent is not None:
            dlg_cols_now = {r[1] for r in conn.execute("PRAGMA table_info(dialogs)").fetchall()}
            if "ai_intent" in dlg_cols_now:
                did = int(
                    conn.execute(
                        """
                        INSERT INTO dialogs (
                            account_id, peer_type, peer_id, username, title, lead_id,
                            last_from_peer, last_message_at, last_message_preview,
                            read_outbox_max_id, ai_intent, created_at, updated_at
                        ) VALUES (?, 'user', ?, ?, ?, ?, ?, ?, ?, 20, ?, ?, ?)
                        """,
                        (
                            acc_id,
                            tg_id,
                            uname,
                            f"Co{idx}",
                            lead_id,
                            1 if has_reply else 0,
                            later,
                            inbound_text or "",
                            ai_intent,
                            now,
                            later,
                        ),
                    ).lastrowid
                )
            else:
                did = int(
                    conn.execute(
                        """
                        INSERT INTO dialogs (
                            account_id, peer_type, peer_id, username, title, lead_id,
                            last_from_peer, last_message_at, last_message_preview,
                            read_outbox_max_id, created_at, updated_at
                        ) VALUES (?, 'user', ?, ?, ?, ?, ?, ?, ?, 20, ?, ?)
                        """,
                        (
                            acc_id,
                            tg_id,
                            uname,
                            f"Co{idx}",
                            lead_id,
                            1 if has_reply else 0,
                            later,
                            inbound_text or "",
                            now,
                            later,
                        ),
                    ).lastrowid
                )
            conn.execute(
                "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, 10, 'out', 'Step 1', ?, ?, ?)",
                (did, now, now, now),
            )
            if has_reply and inbound_text:
                conn.execute(
                    "INSERT INTO messages (dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (?, 11, 'in', ?, ?, ?, ?)",
                    (did, inbound_text, later, later, later),
                )
    conn.commit()


def test_two_proportion_z_test_pure_stdlib_accuracy() -> None:
    z0, p0 = _two_proportion_z_test(10, 100, 10, 100)
    assert z0 == 0.0 and p0 == 1.0

    # Zero-variance edge cases
    assert _two_proportion_z_test(0, 100, 0, 100) == (0.0, 1.0)
    assert _two_proportion_z_test(100, 100, 100, 100) == (0.0, 1.0)
    assert _two_proportion_z_test(5, 0, 10, 100) == (0.0, 1.0)

    # Known significant difference: 6/120 (5%) vs 24/120 (20%)
    z, p = _two_proportion_z_test(6, 120, 24, 120)
    assert z > 3.4
    assert p < 0.001
    # Verify exact match to math.erfc(|z|/sqrt(2))
    assert math.isclose(p, math.erfc(abs(z) / math.sqrt(2.0)), rel_tol=1e-9)


def test_stratified_ab_report_insufficient_winner_negative_filtering_and_balance(tmp_path: Path) -> None:
    conn = _make_conn(tmp_path)
    acc1 = _seed_account(conn, "+905551110001", "s1.session", 2001)
    acc2 = _seed_account(conn, "+905551110002", "s2.session", 2002)

    # Campaign 1: < 100 read per variant -> insufficient_sample + spam filtering test
    c_small = _seed_campaign(conn, [acc1, acc2], "Whales Small AB")
    small_specs = []
    for i in range(20):
        acc = acc1 if i % 2 == 0 else acc2
        if i < 2:
            small_specs.append((acc, "A", True, True, "Sure, send me 3 demo reels", None))
        elif i < 5:
            small_specs.append((acc, "A", True, True, "Stop spamming me!", "not_interested"))
        else:
            small_specs.append((acc, "A", True, False, None, None))
    for i in range(20):
        acc = acc1 if i % 2 == 0 else acc2
        if i < 10:
            small_specs.append((acc, "B", True, True, "Interested, let's talk", "hot_positive"))
        elif i < 12:
            small_specs.append((acc, "B", True, True, "Stop spamming", None))
        else:
            small_specs.append((acc, "B", True, False, None, None))
    _seed_ab_recipients(conn, c_small, specs=small_specs)

    rep_small = compute_stratified_ab_report(conn, campaign_id=c_small)
    assert rep_small["winner_status"] == "insufficient_sample"
    assert rep_small["is_significant"] is False
    assert rep_small["variants"]["A"]["sent"] == 20
    assert rep_small["variants"]["A"]["read"] == 20
    assert rep_small["variants"]["A"]["raw_replies"] == 5
    assert rep_small["variants"]["A"]["positive_replies"] == 2  # "Stop spamming me!" excluded!
    assert rep_small["variants"]["B"]["raw_replies"] == 12
    assert rep_small["variants"]["B"]["positive_replies"] == 10  # "Stop spamming" excluded!
    assert rep_small["stratification"]["is_balanced"] is True
    assert rep_small["stratification"]["max_imbalance_pct"] == 0.0

    # Campaign 2: >= 100 read per variant, balanced 50/50 -> winner_B
    c_win_b = _seed_campaign(conn, [acc1, acc2], "Whales Significant B")
    specs_b = []
    for i in range(120):
        acc = acc1 if i % 2 == 0 else acc2
        # Variant A: 6 positive out of 120 read (5.0%)
        if i < 6:
            specs_b.append((acc, "A", True, True, "Yes, send demo reels", "demo_request"))
        elif i < 10:
            specs_b.append((acc, "A", True, True, "Stop spamming", "not_interested"))
        else:
            specs_b.append((acc, "A", True, False, None, None))
        # Variant B: 24 positive out of 120 read (20.0%)
        if i < 24:
            specs_b.append((acc, "B", True, True, "Yeah sure, let's talk", "hot_positive"))
        else:
            specs_b.append((acc, "B", True, False, None, None))
    _seed_ab_recipients(conn, c_win_b, specs=specs_b)

    rep_b = compute_stratified_ab_report(conn, campaign_id=c_win_b)
    assert rep_b["variants"]["A"]["read"] == 120
    assert rep_b["variants"]["B"]["read"] == 120
    assert rep_b["variants"]["A"]["positive_replies"] == 6
    assert rep_b["variants"]["B"]["positive_replies"] == 24
    assert rep_b["variants"]["A"]["read_to_positive_pct"] == 5.0
    assert rep_b["variants"]["B"]["read_to_positive_pct"] == 20.0
    assert rep_b["variants"]["B"]["positive_reply_rate_pct"] == 20.0
    assert rep_b["z_score"] > 3.4
    assert rep_b["p_value"] < 0.001
    assert rep_b["is_significant"] is True
    assert rep_b["winner_status"] == "winner_B"
    assert rep_b["stratification"]["is_balanced"] is True

    # Campaign 3: Confounded split (acc1 all A, acc2 all B) + no_sig_diff
    c_confounded = _seed_campaign(conn, [acc1, acc2], "Whales Confounded NoDiff")
    specs_c = []
    for i in range(110):
        specs_c.append((acc1, "A", True, i < 12, "Sure, send reels" if i < 12 else None, "hot_positive" if i < 12 else None))
        specs_c.append((acc2, "B", True, i < 14, "Sure, send reels" if i < 14 else None, "hot_positive" if i < 14 else None))
    _seed_ab_recipients(conn, c_confounded, specs=specs_c)

    rep_c = compute_stratified_ab_report(conn, campaign_id=c_confounded)
    assert rep_c["winner_status"] == "no_sig_diff"
    assert rep_c["is_significant"] is False
    assert rep_c["stratification"]["is_balanced"] is False
    assert set(rep_c["stratification"]["imbalanced_account_ids"]) == {acc1, acc2}

    # Campaign 4: Significant winner_A (Variant A beats Variant B with >= 100 read each)
    c_win_a = _seed_campaign(conn, [acc1, acc2], "Whales Significant A")
    specs_a = []
    for i in range(110):
        acc = acc1 if i % 2 == 0 else acc2
        specs_a.append((acc, "A", True, i < 25, "Interested, let's talk" if i < 25 else None, "hot_positive" if i < 25 else None))
        specs_a.append((acc, "B", True, i < 5, "Sure, send reels" if i < 5 else None, "demo_request" if i < 5 else None))
    _seed_ab_recipients(conn, c_win_a, specs=specs_a)
    rep_a = compute_stratified_ab_report(conn, campaign_id=c_win_a)
    assert rep_a["winner_status"] == "winner_A"
    assert rep_a["is_significant"] is True
    assert rep_a["z_score"] < -3.0
    assert rep_a["p_value"] < 0.005
    assert rep_a["stratification"]["is_balanced"] is True

    # Empty campaign returns clean insufficient_sample without error
    c_empty = _seed_campaign(conn, [acc1], "Whales Empty AB")
    rep_empty = compute_stratified_ab_report(conn, campaign_id=c_empty)
    assert rep_empty["winner_status"] == "insufficient_sample"
    assert rep_empty["z_score"] == 0.0
    assert rep_empty["p_value"] == 1.0


# ---------------------------------------------------------------------------
# 3. Cal.com Webhook Attribution & Closed-Loop RP100 + Source ROI Weights
# ---------------------------------------------------------------------------


def test_record_calcom_booking_matches_id_email_username_protects_won_and_dedups(tmp_path: Path) -> None:
    conn = _make_conn(tmp_path)
    now = utc_now()

    l_utm = int(
        conn.execute(
            "INSERT INTO leads (name, company, email, username, lead_source, status, created_at, updated_at) VALUES ('Alice', 'AlphaCo', 'alice@alpha.io', 'alice_alpha', 'treg_apollo', 'talking', ?, ?)",
            (now, now),
        ).lastrowid
    )
    l_email = int(
        conn.execute(
            "INSERT INTO leads (name, company, email, username, lead_source, status, created_at, updated_at) VALUES ('Bob', 'BetaCo', 'Bob@Beta.io', 'bob_beta', 'dexscreener_boosts', 'new', ?, ?)",
            (now, now),
        ).lastrowid
    )
    l_uname = int(
        conn.execute(
            "INSERT INTO leads (name, company, email, username, lead_source, status, created_at, updated_at) VALUES ('Carol', 'GammaCo', '', 'carol_gamma', 'meta_ads', 'waiting', ?, ?)",
            (now, now),
        ).lastrowid
    )
    l_won = int(
        conn.execute(
            "INSERT INTO leads (name, company, email, username, lead_source, status, amount, created_at, updated_at) VALUES ('Dave', 'DeltaCo', 'dave@delta.io', 'dave_delta', 'dexscreener_boosts', 'won', 5000, ?, ?)",
            (now, now),
        ).lastrowid
    )
    conn.commit()

    # 1. Match by UTM lead_id + idempotent retry
    res1 = record_calcom_booking(
        conn,
        {
            "triggerEvent": "BOOKING_CREATED",
            "payload": {
                "uid": "cal_uid_001",
                "title": "SoftUGC 15m Intro",
                "startTime": "2026-12-01T15:00:00Z",
                "metadata": {"utm_lead_id": str(l_utm)},
            },
        },
    )
    assert res1["ok"] is True
    assert res1["matched"] is True
    assert res1["lead_id"] == l_utm
    assert res1["matched_by"] == "lead_id"
    assert res1["status"] == "call_booked"
    assert res1["status_updated"] is True
    assert res1["event_logged"] is True
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (l_utm,)).fetchone()["status"] == "call_booked"

    # Duplicate delivery with same booking uid must NOT duplicate lead_events
    res1_dup = record_calcom_booking(
        conn,
        {
            "triggerEvent": "BOOKING_CREATED",
            "payload": {
                "uid": "cal_uid_001",
                "metadata": {"lead_id": l_utm},
            },
        },
    )
    assert res1_dup["duplicate"] is True
    assert res1_dup["event_logged"] is False
    ev_cnt = conn.execute(
        "SELECT COUNT(*) FROM lead_events WHERE lead_id = ? AND event_type = 'call_booked'",
        (l_utm,),
    ).fetchone()[0]
    assert ev_cnt == 1

    # 2. Match by case-insensitive attendee email
    res2 = record_calcom_booking(
        conn,
        {
            "triggerEvent": "BOOKING_CREATED",
            "payload": {
                "uid": "cal_uid_002",
                "attendees": [{"name": "Bob", "email": "bob@beta.io"}],
            },
        },
    )
    assert res2["matched_by"] == "email"
    assert res2["lead_id"] == l_email
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (l_email,)).fetchone()["status"] == "call_booked"

    # 3. Match by Telegram username
    res3 = record_calcom_booking(
        conn,
        {
            "uid": "cal_uid_003",
            "responses": {"telegram": {"value": "@carol_gamma"}},
        },
    )
    assert res3["matched_by"] == "username"
    assert res3["lead_id"] == l_uname
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (l_uname,)).fetchone()["status"] == "call_booked"

    # 4. Already won lead MUST NOT be downgraded to call_booked, but event IS logged
    res4 = record_calcom_booking(
        conn,
        {
            "uid": "cal_uid_004",
            "email": "dave@delta.io",
        },
    )
    assert res4["ok"] is True
    assert res4["lead_id"] == l_won
    assert res4["status"] == "won"
    assert res4["status_updated"] is False
    assert res4["event_logged"] is True
    assert conn.execute("SELECT status FROM leads WHERE id = ?", (l_won,)).fetchone()["status"] == "won"

    # 5. Unmatched booking returns cleanly
    res_miss = record_calcom_booking(conn, {"email": "ghost@nowhere.example"})
    assert res_miss["ok"] is False
    assert res_miss["matched"] is False
    assert res_miss["reason"] == "lead_not_found"


def test_compute_rp100_and_source_weights_quarantine_boost_and_window(tmp_path: Path) -> None:
    conn = _make_conn(tmp_path)
    acc = _seed_account(conn, "+905559990001", "s_rp.session", 3001)
    camp_id = _seed_campaign(conn, [acc], "Whales EN — TG")
    now = utc_now()
    stale_ts = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%S")
    stale_date = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%d")

    def _add_source_lead(
        source: str,
        idx: int,
        *,
        status: str = "in_progress",
        current_step: int = 1,
        read: bool = True,
        lead_status: str = "new",
        amount: int = 0,
        error_text: str | None = None,
        inbound_text: str | None = None,
        ts: str = now,
        added_date: str | None = None,
    ) -> int:
        tg_id = 500000 + idx
        uname = f"src_{source[:6]}_{idx}"
        lid = int(
            conn.execute(
                """
                INSERT INTO leads (
                    account_id, telegram_user_id, username, name, company,
                    lead_source, status, amount, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (acc, tg_id, uname, f"Lead {idx}", f"Comp{idx}", source, lead_status, amount, ts, ts),
            ).lastrowid
        )
        extra = {"first_in_text": inbound_text} if inbound_text else {}
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, assigned_account_id, sent_account_id,
                telegram_user_id, username, company, step1_text, extra_json,
                read_at, current_step, status, last_sent_at, error_text,
                added_date, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Hi', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                camp_id,
                lid,
                acc,
                acc,
                tg_id,
                uname,
                f"Comp{idx}",
                json.dumps(extra),
                ts if (read and current_step >= 1) else None,
                current_step,
                status,
                ts if current_step >= 1 else None,
                error_text,
                added_date or utc_today(),
                ts,
                ts,
            ),
        )
        return lid

    seq_i = 1
    # Source 1: High-RP100 winner ("dexscreener_boosts") — 20 contacted, 1 won $4,000 -> RP100 = $20,000 -> boost 2.0x
    booked_lead_id = None
    for j in range(20):
        lid = _add_source_lead(
            "dexscreener_boosts",
            seq_i,
            status="replied" if j < 4 else "in_progress",
            lead_status="won" if j == 0 else "new",
            amount=4000 if j == 0 else 0,
            inbound_text="Sure, send me 3 demo reels" if j < 4 else None,
        )
        if j == 1:
            booked_lead_id = lid
        seq_i += 1
    # Closed-loop Cal.com booking for lead #2 in dexscreener_boosts
    assert booked_lead_id is not None
    record_calcom_booking(conn, {"uid": "cal_rp_1", "lead_id": booked_lead_id})

    # Source 2: Solid RP100 winner ("treg_apollo") — 100 contacted (use 25), 1 won $600 -> RP100 = $2,400 -> boost 1.5x
    for j in range(25):
        _add_source_lead(
            "treg_apollo",
            seq_i,
            status="replied" if j < 2 else "in_progress",
            lead_status="won" if j == 0 else "new",
            amount=600 if j == 0 else 0,
            inbound_text="Yes let's talk" if j < 2 else None,
        )
        seq_i += 1

    # Source 3: 0-positive high-junk source ("bad_channel_scraper") — 10 failed channels + 10 contacted (4 spam replies) -> 0.25x quarantine
    for j in range(10):
        _add_source_lead(
            "bad_channel_scraper",
            seq_i,
            status="failed",
            current_step=0,
            read=False,
            error_text="You can't write in this chat (blocked_non_private_chat)",
        )
        seq_i += 1
    for j in range(10):
        _add_source_lead(
            "bad_channel_scraper",
            seq_i,
            status="replied" if j < 4 else "in_progress",
            inbound_text="Stop spamming!" if j < 4 else None,
        )
        seq_i += 1

    # Source 4: Fresh small vein ("rootdata_funded") — 4 contacted, 1 positive -> 1.0x hold
    for j in range(4):
        _add_source_lead(
            "rootdata_funded",
            seq_i,
            status="replied" if j == 0 else "in_progress",
            inbound_text="Interested, send demo" if j == 0 else None,
        )
        seq_i += 1

    # Stale lead outside 30-day window (should be excluded from days=30)
    _add_source_lead(
        "stale_old_vein",
        seq_i,
        lead_status="won",
        amount=9999,
        ts=stale_ts,
        added_date=stale_date,
    )
    conn.commit()

    report = compute_rp100_and_source_weights(conn, days=30)
    by_src = {s["lead_source"]: s for s in report["sources"]}

    assert "stale_old_vein" not in by_src

    dex = by_src["dexscreener_boosts"]
    assert dex["contacted"] == 20
    assert dex["positive_replies"] == 4
    assert dex["calls_booked"] == 1
    assert dex["won_count"] == 1
    assert dex["won_revenue_usd"] == 4000.0
    assert dex["rp100_usd"] == 20000.0  # 4000 * 100 / 20
    assert dex["recommended_quota_weight"] == 2.0
    assert dex["recommendation"] == "boost_high"

    apollo = by_src["treg_apollo"]
    assert apollo["contacted"] == 25
    assert apollo["won_count"] == 1
    assert apollo["won_revenue_usd"] == 600.0
    assert apollo["rp100_usd"] == 2400.0  # 600 * 100 / 25
    assert 1.5 <= apollo["recommended_quota_weight"] <= 2.0

    bad = by_src["bad_channel_scraper"]
    assert bad["contacted"] == 10
    assert bad["positive_replies"] == 0
    assert bad["junk_rate_pct"] == 70.0  # (10 failed channels + 4 spam replies) / 20
    assert bad["recommended_quota_weight"] == 0.25
    assert bad["recommendation"] == "quarantine"

    rootdata = by_src["rootdata_funded"]
    assert rootdata["contacted"] == 4
    assert rootdata["positive_replies"] == 1
    assert rootdata["recommended_quota_weight"] == 1.0
    assert rootdata["recommendation"] == "hold"

    # Weights shortcut matches report
    weights = get_source_roi_weights(conn, days=30)
    assert weights["bad_channel_scraper"] == 0.25
    assert weights["dexscreener_boosts"] == 2.0
    assert 1.5 <= weights["treg_apollo"] <= 2.0
    assert weights["rootdata_funded"] == 1.0


def test_wave_c_sacred_invariants_in_owned_modules() -> None:
    root = Path(_WORKTREE_ROOT)
    for rel in ("leadgen/outreach_copy.py", "app/funnel_analytics.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert "PYTEST_CURRENT_TEST" not in src
    # Variant B templates never contain legacy brand
    seq = build_egobreak_whale_sequence(
        {
            "company": f"TestBrand {LEGACY_FORBIDDEN}",
            "creative_fatigue_days": 30,
        }
    )
    for txt in (seq.step1_text, seq.step2_text, seq.step3_text, seq.steps[1].voice_script_hint):
        assert LEGACY_FORBIDDEN.lower() not in txt.lower()
