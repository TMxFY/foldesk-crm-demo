from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from app.analytics import get_analytics_summary
from app.db import _sql_may_write, connect, init_db, utc_now
from app.inbox import apply_incoming
from app.leads import create_lead
from app.outreach import create_campaign
from leadgen.outreach_copy import check_copy_language


def test_threadsafe_connection_recovers_from_wal_busy_snapshot_and_guards_writable_cte(
    tmp_path: Path,
) -> None:
    """ThreadSafeConnection recovers WAL SQLITE_BUSY_SNAPSHOT only when no dirty writes exist."""
    assert _sql_may_write("SELECT 1") is False
    assert _sql_may_write("-- header\nWITH cte AS (SELECT 1) SELECT * FROM cte") is False
    assert _sql_may_write("WITH cte(v) AS (SELECT '1') UPDATE kv_settings SET value = (SELECT v FROM cte)") is True
    assert _sql_may_write("/* note */ INSERT INTO kv_settings VALUES ('a','b','c')") is True

    db_path = tmp_path / "wal_snapshot.db"
    c1 = connect(db_path)
    c2 = connect(db_path)
    try:
        init_db(c1)
        c1.execute(
            "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('k0', 'v0', ?)",
            (utc_now(),),
        )
        c1.commit()

        # Simulate stale read snapshot on c1 while c2 advances the WAL.
        c1.execute("BEGIN DEFERRED")
        assert c1.execute("SELECT value FROM kv_settings WHERE key = 'k0'").fetchone()[0] == "v0"
        assert c1.in_transaction is True
        assert c1._has_uncommitted_write is False

        c2.execute(
            "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('k2', 'v2', ?)",
            (utc_now(),),
        )
        c2.commit()

        # Outside explicit conn.transaction() with no dirty writes, upgrading stale read snapshot
        # recovers cleanly instead of wedging forever on SQLITE_BUSY_SNAPSHOT (code 517).
        c1.execute(
            "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_last_tick', '2026-11-30T10:00:00Z', ?)",
            (utc_now(),),
        )
        assert c1._has_uncommitted_write is True
        c1.commit()
        assert c1._has_uncommitted_write is False

        val = c2.execute(
            "SELECT value FROM kv_settings WHERE key = 'outreach_autopilot_last_tick'"
        ).fetchone()[0]
        assert val == "2026-11-30T10:00:00Z"

        # Context manager `with c1:` must reset _has_uncommitted_write on clean commit
        with c1:
            c1.execute(
                "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('k_ctx', 'ok', ?)",
                (utc_now(),),
            )
            assert c1._has_uncommitted_write is True
        assert c1._has_uncommitted_write is False
        assert c1._explicit_tx_depth == 0
    finally:
        c1.close()
        c2.close()


def test_follower_graph_wall_clock_cap_checkpoints_rotates_and_preserves_2nd_degree(
    tmp_path: Path,
) -> None:
    """follower_graph_leads honors max_runtime_sec, checkpoints incrementally, rotates seeds, and never loses 2nd-degree queue."""
    from leadgen import follower_graph_leads as fg

    clock = [100.0]
    checkpoints: list[tuple[int, dict[str, Any]]] = []
    seeds_called: list[str] = []

    def fake_treg(endpoint: str, **kwargs: Any):
        clock[0] += 10.0
        if endpoint == fg.EP_X_FOLLOWERS:
            seed = str((kwargs.get("query") or {}).get("screen_name") or "")
            seeds_called.append(seed)
            return 200, {
                "users": [
                    {
                        "screen_name": f"{seed}_founder_1",
                        "name": f"{seed} Founder",
                        "description": f"Founder of {seed}App in Dubai UAE, scaling skincare brand https://{seed}app.ae",
                        "followers_count": 1500,
                        "friends_count": 300,
                    },
                    {
                        "screen_name": f"{seed}_founder_2",
                        "name": f"{seed} CEO",
                        "description": f"CEO of {seed}Beauty in Riyadh Saudi Arabia https://{seed}beauty.sa",
                        "followers_count": 2200,
                        "friends_count": 200,
                    },
                ],
                "next_cursor_str": "cur_next_1",
            }, 0.001
        if endpoint == fg.EP_X_POSTS:
            return 200, {
                "tweets": [
                    {
                        "full_text": "Scaling our skincare D2C store in Dubai, looking for UGC video creators!",
                        "created_at": "Mon Nov 25 10:00:00 +0000 2026",
                    }
                ]
            }, 0.001
        return 200, {}, 0.001

    def fake_jev(_state_md: str) -> dict[str, Any]:
        return {
            "fit": 1.9,
            "enough": 0.9,
            "role": "founder",
            "business_type": "d2c_physical",
            "is_gcc_mena": 0.95,
        }

    # Pre-seed a 2nd-degree queue entry and verify it is NOT silently lost when wall_clock hits early
    initial_state = {
        "second_degree_queue": [
            {"platform": "x", "handle": "queued_2nd_deg", "degree": "2", "added_at": "2026-11-30"}
        ],
    }

    leads1, state1, stats1 = fg.collect_follower_leads(
        state=initial_state,
        market_profile="gcc_december",
        platforms=("x",),
        seeds_x=("seedA", "seedB", "seedC", "seedD"),
        seeds_ig=(),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=4.0,
        ofm_share_pct=0,
        max_followers_per_seed=50,
        max_runtime_sec=25.0,
        clock_fn=lambda: clock[0],
        checkpoint_fn=lambda lds, st, st_meta: checkpoints.append((len(lds), dict(st))),
        treg_call_fn=fake_treg,
        jev_direct_fn=fake_jev,
        jev_cache_path=None,
    )

    assert "wall_clock" in str(stats1.get("stop_reason") or "")
    assert len(leads1) >= 1
    assert len(checkpoints) >= 1
    assert state1.get("seen")
    assert seeds_called[0] == "seedA"
    assert "seedD" not in seeds_called
    assert any(
        e.get("handle") == "queued_2nd_deg" for e in (state1.get("second_degree_queue") or [])
    ), "unvisited 2nd-degree seed must remain in queue after wall_clock_cap"

    # dry_run must preserve seed_rr_offsets in returned state
    _, dry_state, _ = fg.collect_follower_leads(
        state=state1,
        platforms=("x",),
        seeds_x=("seedA", "seedB", "seedC", "seedD"),
        seeds_ig=(),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        dry_run=True,
        jev_cache_path=None,
    )
    assert dry_state.get("seed_rr_offsets") == state1.get("seed_rr_offsets")

    # Second run with saved state1 must rotate away from seedA first.
    seeds_called.clear()
    clock[0] = 200.0
    leads2, state2, stats2 = fg.collect_follower_leads(
        state=state1,
        market_profile="gcc_december",
        platforms=("x",),
        seeds_x=("seedA", "seedB", "seedC", "seedD"),
        seeds_ig=(),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=4.0,
        ofm_share_pct=0,
        max_followers_per_seed=50,
        max_runtime_sec=25.0,
        clock_fn=lambda: clock[0],
        treg_call_fn=fake_treg,
        jev_direct_fn=fake_jev,
        jev_cache_path=None,
    )
    assert seeds_called, "second run must process next rotated seed"
    assert seeds_called[0] != "seedA", f"expected seed rotation after seedA, got {seeds_called}"
    assert len(leads2) >= 1


def test_gcc_arabic_routing_blocks_sonnet_en_injection_and_preserves_ar_campaign_lang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GCC/MENA AR recipients stay pending+Arabic across v2 ingest, sync, EN-lead routing, and live RELAYFAST_API_KEY."""
    from app import leadgen_settings as ls_mod
    from leadgen import outreach_copy as oc_mod
    from leadgen import vps_autonomous_replenish as repl

    # Simulate live VPS env where RELAYFAST_API_KEY & CRMTG_AUTO_SONNET are active!
    monkeypatch.setenv("RELAYFAST_API_KEY", "test-live-key")
    monkeypatch.setenv("CRMTG_AUTO_SONNET", "1")
    sonnet_called = {"n": 0}

    def forbid_legacy_sonnet(batch, **kwargs):
        sonnet_called["n"] += 1
        return [
            {
                "step1_text": "Hey,\n\nSaw your brand. We run SoftUGC on revshare/CPA.",
                "first_touch": "Hey,\n\nSaw your brand. We run SoftUGC on revshare/CPA.",
                "audience": "buyers",
            }
            for _ in batch
        ]

    monkeypatch.setattr(oc_mod, "generate_vlad_sonnet_batch", forbid_legacy_sonnet)

    db_path = tmp_path / "gcc_ar_sync.db"
    conn = connect(db_path)
    init_db(conn)
    try:
        camp = create_campaign(
            conn,
            name="GCC / MENA — TG",
            daily_limit=30,
            status="draft",
            segment="gcc_mena",
            language="ar",
            copy_profile="gcc_mena_ar",
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"},
                {"step_order": 2, "delay_hours": 48, "template_text": "{step2_text}"},
                {"step_order": 3, "delay_hours": 96, "template_text": "{step3_text}"},
            ],
        )

        en_s1 = "Hey,\n\nSaw Rhea Beauty. Running Meta video ads means rising CPMs. Want 3 demo reels?"
        en_s2 = "Hey, regarding last message, we could bring you 500K-2M reach to your targeted audience."
        en_s3 = "Hey, bumping this up. Want to test 3 reels?"

        # Path A: English-bio GCC lead routed via ingest_v2_routed_leads must NOT downgrade campaign language to 'en'
        repl.ingest_v2_routed_leads(
            conn,
            [
                {
                    "username": "ahmed_gcc_v2",
                    "name": "Ahmed Nasr",
                    "company": "Rhea Beauty",
                    "website": "https://rheabeauty.ae",
                    "country_code": "AE",
                    "bio": "Founder of Rhea Beauty in Dubai UAE",
                    "segment": "gcc_mena",
                    "language": "en",
                    "source": "meta_ads",
                    "icp_score": 88,
                    "first_touch": en_s1,
                    "step1_text": en_s1,
                    "step2_text": en_s2,
                    "followup_1": en_s2,
                    "step3_text": en_s3,
                    "followup_2": en_s3,
                }
            ],
            cfg={"active_market_profile": "gcc_december", "auto_push_to_crm": True},
            auto_push=True,
        )
        camp_after = conn.execute(
            "SELECT language, copy_profile FROM campaigns WHERE id = ?", (camp["id"],)
        ).fetchone()
        assert camp_after["language"] == "ar", "EN GCC lead must NEVER downgrade GCC / MENA — TG to en"
        assert camp_after["copy_profile"] == "gcc_mena_ar"

        rec_a = conn.execute(
            "SELECT status, error_text, step1_text, step2_text, step3_text FROM campaign_recipients WHERE campaign_id = ? AND username = ?",
            (camp["id"], "ahmed_gcc_v2"),
        ).fetchone()
        assert rec_a is not None
        assert rec_a["status"] == "pending", f"got failed: {rec_a['error_text']}"
        assert not rec_a["error_text"]
        assert check_copy_language(rec_a["step1_text"], "ar")[0] is True
        assert check_copy_language(rec_a["step2_text"], "ar")[0] is True
        assert check_copy_language(rec_a["step3_text"], "ar")[0] is True

        # Path B: push_discovered_now from final.jsonl with RELAYFAST_API_KEY active
        state_dir = tmp_path / "leadgen_state"
        state_dir.mkdir(parents=True, exist_ok=True)
        final_file = state_dir / "raw_20261130_100000.final.jsonl"
        final_file.write_text(
            json.dumps(
                {
                    "username": "omar_oud_oman",
                    "name": "Omar Al-Harthy",
                    "company": "OUD WORLD OMAN",
                    "project": "OUD WORLD OMAN",
                    "website": "https://oudworld.om",
                    "project_url": "https://oudworld.om",
                    "country_code": "OM",
                    "segment": "gcc_mena",
                    "language": "ar",
                    "language_hint": "ar",
                    "source": "meta_ads",
                    "icp_score": 86,
                    "first_touch": en_s1,
                    "step1_text": en_s1,
                    "step2_text": en_s2,
                    "followup_1": en_s2,
                    "step3_text": en_s3,
                    "followup_2": en_s3,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        ls_mod.save_leadgen_config(
            conn,
            {
                "enabled": True,
                "auto_push_to_crm": True,
                "active_market_profile": "gcc_december",
            },
        )
        monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))
        ls_mod.push_discovered_now(conn)

        assert sonnet_called["n"] == 0, "legacy EN Sonnet enricher must NEVER run on gcc_mena_ar campaign"
        rec_b = conn.execute(
            "SELECT status, error_text, step1_text, step2_text, step3_text FROM campaign_recipients WHERE campaign_id = ? AND username = ?",
            (camp["id"], "omar_oud_oman"),
        ).fetchone()
        assert rec_b is not None
        assert rec_b["status"] == "pending", f"got failed: {rec_b['error_text']}"
        assert not rec_b["error_text"]
        assert check_copy_language(rec_b["step1_text"], "ar")[0] is True
        assert check_copy_language(rec_b["step2_text"], "ar")[0] is True
        assert check_copy_language(rec_b["step3_text"], "ar")[0] is True
    finally:
        conn.close()


def test_tg_llm_qualify_enforces_total_deadline_and_nonblocking_daemon_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """call_llm_retry stops at deadline_mono and stuck HTTP batches do not block qualify_loaded exit."""
    from leadgen import tg_llm_qualify as qmod

    attempted: list[str] = []
    monkeypatch.setattr(qmod, "chain", lambda: ["model_a", "model_b", "model_c"])
    monkeypatch.setattr(qmod, "note_failure", lambda *_a, **_kw: True)

    def slow_call_llm(batch, model, timeout=None):
        attempted.append(model)
        raise qmod.requests.ReadTimeout("simulated timeout")

    monkeypatch.setattr(qmod, "call_llm", slow_call_llm)

    with pytest.raises(TimeoutError):
        qmod.call_llm_retry([{"name": "Acme"}], deadline_mono=time.monotonic() - 1.0)
    assert attempted == []

    # Verify daemon workers return promptly on deadline even when a batch hangs indefinitely
    monkeypatch.setattr(qmod, "DEADLINE_SEC", 0.35)
    monkeypatch.setattr(qmod, "API_KEY", "test-key")
    monkeypatch.setenv("RELAYFAST_API_KEY", "test-key")
    monkeypatch.setattr(qmod, "_run_typesafe_safely", lambda rows: [None] * len(rows))
    monkeypatch.setattr(qmod, "call_llm_retry", lambda batch, deadline_mono=None: time.sleep(30))

    t0 = time.monotonic()
    q_list: list[dict] = []
    out, dropped = qmod.qualify_loaded(
        [{"name": "Founder A", "company": "AcmeApp", "bio": "Founder of AcmeApp SaaS"}],
        batch_size=12,
        quarantine_out=q_list,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"qualify_loaded hung for {elapsed:.2f}s despite short deadline"
    assert out == []
    assert dropped == 1
    assert any("TimeoutError" in str(r.get("quarantine_reason") or "") for r in q_list)


def test_budget_guard_allows_treg_end_to_end_when_only_monid_balance_unavailable() -> None:
    """A transient monid CLI outage must not block check_and_reserve_budget or follower_graph for healthy treg."""
    from leadgen import follower_graph_leads as fg
    from leadgen.budget_guard import (
        check_and_reserve_budget,
        check_balances_and_alert,
        is_provider_paid_allowed,
    )

    conn = connect(":memory:")
    init_db(conn)
    try:
        state = check_balances_and_alert(
            conn,
            treg_balance_fn=lambda: 7.95,
            monid_balance_fn=lambda: None,
            notify_fn=lambda _msg: True,
            day="2026-11-30",
        )
        # Preserve legacy global fail-closed contract
        assert state.paid_allowed is False
        assert "monid_balance_unavailable" in state.stop_reason
        # Per-provider helper AND DB-backed check_and_reserve_budget allow treg, block monid
        assert is_provider_paid_allowed(state, "treg") is True
        assert is_provider_paid_allowed(state, "monid") is False

        ok_treg, reason_treg = check_and_reserve_budget(
            conn, provider="treg", estimated_cost=0.01, day="2026-11-30"
        )
        assert ok_treg is True, f"treg wrongly blocked by monid outage: {reason_treg}"

        ok_monid, reason_monid = check_and_reserve_budget(
            conn, provider="monid", estimated_cost=0.01, day="2026-11-30"
        )
        assert ok_monid is False
        assert "monid_balance_unavailable" in reason_monid

        # End-to-end with follower_graph_leads passing real conn
        def fake_treg(endpoint: str, **kwargs: Any):
            if endpoint == fg.EP_X_FOLLOWERS:
                return 200, {
                    "users": [
                        {
                            "screen_name": "dubai_brand_ceo",
                            "name": "Tariq",
                            "description": "Founder of LuxeSkin Dubai UAE https://luxeskin.ae",
                            "followers_count": 3000,
                            "friends_count": 200,
                        }
                    ],
                    "next_cursor_str": "",
                }, 0.001
            if endpoint == fg.EP_X_POSTS:
                return 200, {
                    "tweets": [
                        {
                            "full_text": "Scaling our D2C skincare store in Dubai with reels!",
                            "created_at": "Mon Nov 25 10:00:00 +0000 2026",
                        }
                    ]
                }, 0.001
            return 200, {}, 0.001

        leads, _st, stats = fg.collect_follower_leads(
            day=fg.date(2026, 11, 30),
            state={},
            platforms=("x",),
            seeds_x=("sallaapp",),
            seeds_ig=(),
            seeds_x_ofm=(),
            seeds_ig_ofm=(),
            budget_usd=2.0,
            ofm_share_pct=0,
            conn=conn,
            treg_call_fn=fake_treg,
            jev_direct_fn=lambda _s: {
                "fit": 1.9,
                "enough": 0.9,
                "role": "founder",
                "business_type": "d2c_physical",
                "is_gcc_mena": 0.95,
            },
            jev_cache_path=None,
        )
        assert len(leads) == 1, f"follower_graph blocked despite healthy treg: {stats}"
        assert "monid" not in str(stats.get("stop_reason") or "")
    finally:
        conn.close()


def test_ssot_analytics_payload_budget_and_dangling_lead_dialog_heal(tmp_path: Path) -> None:
    """Analytics summary stays <=60KB even under heavy accounts/campaigns load, and dangling dialog_id heals cleanly."""
    from scripts.proactive_audit import _audit_ssot_statistics, _heal_lead_dialog_links

    db_path = tmp_path / "ssot_budget.db"
    conn = connect(db_path)
    init_db(conn)
    try:
        now = utc_now()
        long_spam_err = (
            "@SpamBot: I'm afraid some Telegram users found your messages annoying and forwarded "
            "them to our team of moderators for inspection. The moderators have confirmed the "
            "report and your account is now limited until 3 Dec 2026, 11:04 UTC. "
            "While the account is limited, you will not be able to do certain things on Telegram."
        )
        acc_ids: list[int] = []
        for idx in range(12):
            health = "frozen" if idx in (2, 5, 9) else ("unauthorized" if idx in (4, 10) else "active")
            err = long_spam_err if health != "active" else None
            aid = int(
                conn.execute(
                    """
                    INSERT INTO accounts (
                        phone, session_path, status, health, last_error,
                        telegram_username, telegram_name, daily_limit, created_at, updated_at
                    ) VALUES (?, ?, 'connected', ?, ?, ?, ?, 20, ?, ?)
                    """,
                    (
                        f"+799900000{idx:02d}",
                        f"data/sessions/acc_{idx}.session",
                        health,
                        err,
                        f"sales_agent_{idx}",
                        f"Sales Agent {idx}",
                        now,
                        now,
                    ),
                ).lastrowid
            )
            acc_ids.append(aid)

        for cidx in range(10):
            create_campaign(
                conn,
                name=f"SoftUGC Campaign #{cidx}",
                status="running" if cidx < 2 else "draft",
                account_id=acc_ids[0],
                account_ids=acc_ids,
                daily_limit=30,
                steps=[{"step_order": 1, "delay_hours": 0, "template_text": "Hey {name}"}],
            )

        lead = create_lead(
            conn,
            name="Dangling Lead",
            username="dangling_peer",
            telegram_user_id=555001,
            status="talking",
            account_id=acc_ids[0],
        )
        dlg = apply_incoming(
            conn,
            acc_ids[0],
            {
                "telegram_user_id": 555001,
                "username": "dangling_peer",
                "name": "Dangling Lead",
                "text": "Interested, send details!",
                "telegram_message_id": 42,
                "sent_at": now,
                "direction": "in",
                "peer_type": "user",
            },
        )
        # Also create an orphaned dangling lead with NO live dialog at all
        orphan_lead = create_lead(
            conn,
            name="Orphan Dangling",
            username="orphan_peer",
            status="new",
            account_id=acc_ids[0],
        )
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("UPDATE leads SET dialog_id = 999999 WHERE id = ?", (lead["id"],))
        conn.execute("UPDATE leads SET dialog_id = 888888 WHERE id = ?", (orphan_lead["id"],))
        conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")

        audit_before = _audit_ssot_statistics(conn)
        assert audit_before["ok"] is False
        assert any("ssot_waiting_parity_mismatch" in x for x in audit_before["issues"])

        healed = _heal_lead_dialog_links(conn)
        assert healed["repaired"] >= 2
        fixed_dlg_id = conn.execute("SELECT dialog_id FROM leads WHERE id = ?", (lead["id"],)).fetchone()[0]
        assert int(fixed_dlg_id) == int(dlg["id"])
        orphan_dlg_id = conn.execute("SELECT dialog_id FROM leads WHERE id = ?", (orphan_lead["id"],)).fetchone()[0]
        assert orphan_dlg_id is None

        summary = get_analytics_summary(conn, period="30d")
        payload_bytes = len(json.dumps(summary, ensure_ascii=False).encode("utf-8"))
        assert payload_bytes <= 60 * 1024, f"analytics payload too large: {payload_bytes} > 61440"
        audit_after = _audit_ssot_statistics(conn)
        assert audit_after["ok"] is True, f"audit still failing: {audit_after['issues']}"
    finally:
        conn.close()


def test_start_connected_watches_isolates_sync_errors_so_all_accounts_and_autopilot_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One account failing initial dialog sync must never abort remaining watches or autopilot startup."""
    import asyncio
    from types import SimpleNamespace
    import app.main as main_mod

    db_path = tmp_path / "boot_resilience.db"
    conn = connect(db_path)
    init_db(conn)
    try:
        conn.execute(
            "INSERT INTO accounts (telegram_name, phone, telegram_username, provider, session_path, status, health, created_at, updated_at) VALUES (?, ?, ?, 'telegram', ?, 'connected', 'active', '2026-11-30T10:00:00', '2026-11-30T10:00:00')",
            ("Acc1", "+10000000001", "acc1_test", str(tmp_path / "1.session")),
        )
        conn.execute(
            "INSERT INTO accounts (telegram_name, phone, telegram_username, provider, session_path, status, health, created_at, updated_at) VALUES (?, ?, ?, 'telegram', ?, 'connected', 'active', '2026-11-30T10:00:00', '2026-11-30T10:00:00')",
            ("Acc2", "+10000000002", "acc2_test", str(tmp_path / "2.session")),
        )
        conn.commit()
        a1, a2 = [
            int(r[0]) for r in conn.execute("SELECT id FROM accounts ORDER BY id ASC").fetchall()
        ]

        watched: list[str] = []

        class _StubGateway:
            def __init__(self) -> None:
                self._events: dict[str, asyncio.Event] = {}

            def listening_event(self, sp: str) -> asyncio.Event:
                return self._events.setdefault(sp, asyncio.Event())

            async def load_inbox(self, sp: str, limit: int = 30) -> list[dict]:
                return [{"telegram_user_id": 999, "username": "peer_x", "name": "Peer X"}]

            async def watch_private(self, sp: str, on_message, **kwargs) -> None:
                watched.append(sp)
                self.listening_event(sp).set()
                await asyncio.sleep(30)

        gw = _StubGateway()
        sync_calls: list[int] = []

        async def _flaky_sync(app, c, account_id: int, people, **kwargs):
            sync_calls.append(account_id)
            if account_id == a1:
                raise sqlite3.OperationalError("simulated transient sync failure on account 1")
            return 0

        monkeypatch.setattr(main_mod, "_sync_and_publish_dialogs", _flaky_sync)
        monkeypatch.setattr(main_mod, "is_ephemeral_runtime", lambda: True)

        async def _run() -> None:
            fake_app = SimpleNamespace(
                state=SimpleNamespace(
                    conn=conn,
                    gateway=gw,
                    wa_gateway=None,
                    inbox_synced=set(),
                    inbox_sync_lock=asyncio.Lock(),
                    inbox_tasks={},
                    inbox_hub=SimpleNamespace(publish=lambda *a, **kw: None, publish_event=lambda *a, **kw: None),
                    watch_retry_delay=0.1,
                    autopilot_task=None,
                    autopilot_interval=30.0,
                )
            )
            await main_mod.start_connected_watches(fake_app)
            assert a1 in fake_app.state.inbox_tasks and not fake_app.state.inbox_tasks[a1].done()
            assert a2 in fake_app.state.inbox_tasks and not fake_app.state.inbox_tasks[a2].done()
            assert len(watched) == 2
            assert a2 in fake_app.state.inbox_synced
            assert a1 not in fake_app.state.inbox_synced
            await main_mod.stop_inbox_watches(fake_app)

        asyncio.run(_run())
        assert sync_calls == [a1, a2]
    finally:
        conn.close()


def test_budget_guard_record_enrichment_spend_recovers_from_wal_busy_snapshot(tmp_path: Path) -> None:
    """Raw sqlite3 connections holding a stale WAL read snapshot must recover cleanly in record_enrichment_spend."""
    from leadgen.budget_guard import (
        ensure_enrichment_ledger_table,
        get_daily_enrichment_spend,
        record_enrichment_spend,
    )

    db_path = tmp_path / "wal_budget.db"
    init_conn = connect(db_path)
    init_db(init_conn)
    ensure_enrichment_ledger_table(init_conn)
    init_conn.close()

    # Raw sqlite3.Connection (no ThreadSafeCursor wrapper) simulating external CLI subprocess
    raw_a = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    raw_b = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        raw_a.execute("PRAGMA journal_mode = WAL")
        raw_a.execute("PRAGMA busy_timeout = 5000")
        raw_b.execute("PRAGMA busy_timeout = 5000")

        # Put raw_a into an open WAL read snapshot BEFORE raw_b commits a write -> triggers SQLITE_BUSY_SNAPSHOT (517)
        raw_a.execute("BEGIN DEFERRED")
        raw_a.execute("SELECT COUNT(*) FROM enrichment_ledger").fetchone()

        raw_b.execute(
            "INSERT INTO kv_settings (key, value, updated_at) VALUES (?, ?, ?)",
            ("concurrent_writer_marker", "1", "2026-11-30T12:19:04"),
        )
        raw_b.commit()

        # Must recover from SQLITE_BUSY_SNAPSHOT instead of crashing follower_graph with `database is locked`
        record_enrichment_spend(
            raw_a,
            provider="treg",
            endpoint="treg.instagram.user.profile",
            lead_key="ig:test_handle",
            cost_usd=0.0025,
            hit=True,
            day="2026-11-30",
        )
        assert get_daily_enrichment_spend(raw_b, day="2026-11-30", provider="treg") == pytest.approx(0.0025)
    finally:
        raw_a.close()
        raw_b.close()
