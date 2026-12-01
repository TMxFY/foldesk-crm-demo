"""December 3-channel launch tests for leadgen/vps_autonomous_replenish.py.

Covers:
- Cold Email (Warmbly) OFF by default (`CRMTG_COLD_EMAIL_ENABLED`)
- 3-channel active_channels telemetry vs 4-channel when explicitly enabled
- Unique email_backlog_count & Maritime x_sidecar_candidates_count across JSONL + SQLite + reroute queue
- Zero Warmbly live enqueue while Cold Email is OFF
- December starter treg budget visibility (`treg_spent_usd`, `remaining_daily_cap_usd`)
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
from typing import Any

import pytest

from app.db import connect, init_db, utc_now
from app.leadgen_settings import (
    DEFAULT_WHALES_TG_STEPS,
    get_leadgen_config,
    save_leadgen_config,
)
from app.outreach import create_campaign
from app.warmbly_bridge import ensure_warmbly_tables
from leadgen import budget_guard
from leadgen import vps_autonomous_replenish as repl


def _setup_isolated_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[sqlite3.Connection, Path]:
    state_dir = tmp_path / "leadgen_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "leadgen_config.json"
    db_path = tmp_path / "crm_dec_replenish.db"
    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("CRMTG_DB_PATH", str(db_path))
    monkeypatch.setenv("RELAYFAST_API_KEY", "rk-test-dec-3ch")
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)
    monkeypatch.delenv("CRMTG_SKIP_INLINE_FOLLOWER_GRAPH", raising=False)
    conn = connect(db_path)
    init_db(conn)
    return conn, state_dir


def _configure_minimal_b2b_run(conn: sqlite3.Connection) -> None:
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=140,
        status="running",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=True,
        segment="whale",
        language="en",
    )
    cfg = get_leadgen_config(conn)
    cfg["enabled"] = True
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
    cfg["b2b"]["enabled"] = True
    cfg["b2b"]["tg_groups_new"] = []
    cfg["b2b"]["tg_groups_old"] = []
    cfg["b2b"]["limits"]["external_limit"] = 0
    cfg["b2b"]["sources"] = {
        "buyer_catalogs": False,
        "whop_content_rewards": False,
        "tiktok_ads": False,
        "tiktok_shop": False,
        "app_stores": False,
        "ats_hiring": False,
        "ph_detailed": False,
        "d2c_whatsapp": False,
        "facebook_groups": False,
        "meta_ads": False,
        "social_x_reddit": False,
        "yc_ph": True,
        "tg_groups": False,
        "ofm_groups": False,
        "channel_graph": False,
        "tg_ad_spy": False,
        "tma_apps": False,
        "tg_catalog_discovery": False,
        "follower_graph": False,
        "dexscreener_boosts": False,
        "rootdata_funded": False,
        "treg_apollo": False,
    }
    save_leadgen_config(conn, cfg)


def test_is_cold_email_enabled_defaults_false_and_parses_truthy_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)
    assert repl.is_cold_email_enabled() is False
    assert repl.get_active_outreach_channels() == [
        "telegram",
        "whatsapp_non_us",
        "x_sidecar",
    ]

    for falsy in ("", "0", "false", "False", "no", "off", "disabled", "  0  "):
        monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", falsy)
        assert repl.is_cold_email_enabled() is False
        assert repl.get_active_outreach_channels() == [
            "telegram",
            "whatsapp_non_us",
            "x_sidecar",
        ]

    for truthy in ("1", "true", "TRUE", "yes", "Yes", "on", " 1 "):
        monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", truthy)
        assert repl.is_cold_email_enabled() is True
        assert repl.get_active_outreach_channels() == [
            "telegram",
            "whatsapp_non_us",
            "x_sidecar",
            "warmbly_email",
        ]


def test_replenish_summary_default_3_channel_backlog_x_sidecar_and_zero_warmbly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, state_dir = _setup_isolated_env(tmp_path, monkeypatch)
    _configure_minimal_b2b_run(conn)
    monkeypatch.setattr(
        repl,
        "emit_leadgen_daily_digest",
        lambda *a, **kw: {"daily_sent": False, "error": None},
    )

    # Spy on Warmbly bridge to assert zero live/dry enqueue while Cold Email is OFF
    import app.warmbly_bridge as warmbly_bridge

    warmbly_calls: list[dict[str, Any]] = []

    def _spy_warmbly(*args: Any, **kwargs: Any) -> dict[str, Any]:
        warmbly_calls.append({"args": args, "kwargs": kwargs})
        return {"enqueued": 1}

    monkeypatch.setattr(warmbly_bridge, "enqueue_leads_to_warmbly", _spy_warmbly)

    # Seed direct_x_leads.jsonl:
    # - 1 plain email-only (backlog #1)
    # - 1 email + US +1 phone (US WA blocked -> backlog #2)
    # - 1 email + invalid X URL /explore (not X candidate -> backlog #3)
    # - 1 closed/replied email-only (excluded)
    # - 1 X-only lead (x_sidecar #1)
    # - 1 X + email lead (x_sidecar #2, NOT in email_backlog)
    now = utc_now()
    dx_rows = [
        {
            "id": "dx:email1",
            "company": "MailOnlyCo",
            "work_email": "ceo@mailonly.io",
            "icp_score": 82,
            "tg_bridge_attempted_at": now,
        },
        {
            "id": "dx:email_us",
            "company": "USBrandCo",
            "email": "founder@usbrand.io",
            "phone": "+14155550199",
            "icp_score": 84,
            "tg_bridge_attempted_at": now,
        },
        {
            "id": "dx:bad_x_email",
            "company": "ExploreFallbackCo",
            "email": "growth@explorefallback.io",
            "x_url": "https://x.com/explore",
            "icp_score": 80,
            "tg_bridge_attempted_at": now,
        },
        {
            "id": "dx:replied",
            "company": "AlreadyDoneCo",
            "email": "done@alreadydone.io",
            "status": "replied",
            "icp_score": 88,
            "tg_bridge_attempted_at": now,
        },
        {
            "id": "dx:x1",
            "company": "XOnlyStartup",
            "founder_x": "https://x.com/xonly_founder",
            "icp_score": 89,
            "tg_bridge_attempted_at": now,
        },
        {
            "id": "dx:x_and_email",
            "company": "XAndMailApp",
            "founder_x": "@xandmail_ceo",
            "email": "ceo@xandmail.io",
            "icp_score": 91,
            "tg_bridge_attempted_at": now,
        },
    ]
    (state_dir / "direct_x_leads.jsonl").write_text(
        "\n".join(json.dumps(r) for r in dx_rows) + "\n",
        encoding="utf-8",
    )

    # Seed SQLite leads:
    # - duplicate of ceo@mailonly.io as social_manual mailto: (deduplicated -> still #1)
    # - unique SQLite email-only lead (backlog #4)
    # - unique SQLite US +1 WA + email lead (US WA blocked -> backlog #5)
    # - TG personal handle + email (active on TG -> NOT backlog)
    # - non-US WA + email (active on WA -> NOT backlog)
    # - social_manual X lead (x_sidecar #3, NOT backlog)
    conn.executemany(
        """
        INSERT INTO leads (
            name, company, email, username, phone, provider, segment, manual_action_url,
            status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                "Dup Mail",
                "MailOnlyCo",
                "ceo@mailonly.io",
                None,
                None,
                "email",
                "social_manual",
                "mailto:ceo@mailonly.io",
                "new",
                now,
                now,
            ),
            (
                "Sql Mail Only",
                "SqlBacklogCo",
                "ops@sqlbacklog.io",
                "",
                "",
                "email",
                "social_manual",
                "mailto:ops@sqlbacklog.io",
                "new",
                now,
                now,
            ),
            (
                "Sql US WA",
                "USOnlyApp",
                "ceo@usonlyapp.com",
                "",
                "+13105550144",
                "whatsapp",
                "whale",
                None,
                "new",
                now,
                now,
            ),
            (
                "TG Whale",
                "TgActiveCo",
                "ceo@tgactive.io",
                "tg_active_ceo",
                "",
                "telegram",
                "whale",
                None,
                "new",
                now,
                now,
            ),
            (
                "Dubai WA Whale",
                "DubaiActiveCo",
                "ceo@dubaiactive.ae",
                "",
                "+971501234567",
                "whatsapp",
                "whale",
                None,
                "new",
                now,
                now,
            ),
            (
                "Sql X Founder",
                "SqlXApp",
                "founder@sqlxapp.io",
                "",
                "",
                "social_manual",
                "social_manual",
                "https://x.com/sqlx_founder",
                "new",
                now,
                now,
            ),
        ],
    )
    # Paid-Stars reroute queue entry routed to email_backlog (backlog #6)
    conn.execute(
        """
        INSERT OR REPLACE INTO kv_settings (key, value, updated_at)
        VALUES ('wave_c_paid_stars_reroute_queue', ?, ?)
        """,
        (
            json.dumps(
                [
                    {
                        "lead_id": 999,
                        "email": "stars@paidstarsfallback.io",
                        "fallback_channels": ["messenger_bridge_enrichment", "email_backlog"],
                    }
                ]
            ),
            now,
        ),
    )
    conn.commit()

    captured_sub_envs: list[dict[str, str]] = []

    def tracking_runner(cmd: list[str] | str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_sub_envs.append(dict(env))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res = repl.run_autonomous_replenish(
        conn,
        runner=tracking_runner,
        max_waves=1,
        budget_treg_balance_fn=lambda: 18.50,
        budget_monid_balance_fn=lambda: 9.25,
    )

    assert res["ok"] is True
    assert res["cold_email_enabled"] is False
    assert res["active_channels"] == ["telegram", "whatsapp_non_us", "x_sidecar"]
    assert "warmbly_email" not in res["active_channels"]
    # US +13105550144 is now eligible for WAHA by default instead of parked in email_backlog
    assert res["email_backlog_count"] == 5
    assert res["x_sidecar_candidates_count"] == 3
    assert res["budget_state"]["treg_balance_usd"] == 18.50
    assert res["budget_state"]["daily_cap_usd"] == 25.0
    assert res["budget_state"]["treg_spent_usd"] == 0.0
    assert res["budget_state"]["remaining_daily_cap_usd"] == 25.0
    assert warmbly_calls == []
    assert captured_sub_envs and all(
        e.get("CRMTG_COLD_EMAIL_ENABLED") == "0" for e in captured_sub_envs
    )

    # Verify last_run_summary.json persists all 3-channel telemetry fields
    last_summary = json.loads((state_dir / "last_run_summary.json").read_text(encoding="utf-8"))
    assert last_summary["cold_email_enabled"] is False
    assert last_summary["active_channels"] == ["telegram", "whatsapp_non_us", "x_sidecar"]
    assert last_summary["email_backlog_count"] == 5
    assert last_summary["x_sidecar_candidates_count"] == 3
    conn.close()


def test_replenish_cold_email_toggle_on_and_split_channel_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, state_dir = _setup_isolated_env(tmp_path, monkeypatch)
    _configure_minimal_b2b_run(conn)
    monkeypatch.setattr(
        repl,
        "emit_leadgen_daily_digest",
        lambda *a, **kw: {"daily_sent": False, "error": None},
    )

    # 1) split_tg_and_direct_x_leads with Cold Email OFF (default)
    final_off = state_dir / "batch_off.final.jsonl"
    dx_off = state_dir / "dx_off.jsonl"
    final_off.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "r1",
                        "company": "EmailOffCo",
                        "work_email": "ceo@emailoff.io",
                        "icp_score": 84,
                    }
                ),
                json.dumps(
                    {
                        "id": "r2",
                        "company": "XRouteCo",
                        "founder_x": "https://x.com/xroute_ceo",
                        "work_email": "ceo@xroute.io",
                        "icp_score": 88,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    sp_off = repl.split_tg_and_direct_x_leads(final_off, dx_off)
    assert sp_off == {"tg_wa_kept": 0, "direct_x_added": 2, "dropped": 0}
    rows_off = {
        r["id"]: r
        for r in [json.loads(ln) for ln in dx_off.read_text(encoding="utf-8").splitlines() if ln.strip()]
    }
    assert rows_off["r1"]["channel_route"] == "email_backlog"
    assert rows_off["r1"]["needs_messenger_bridge"] is True
    assert rows_off["r2"]["channel_route"] == "x_dm_sidecar"

    # 2) Toggle Cold Email ON -> active_channels includes warmbly_email & split routes email-only to warmbly_email
    monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", "1")
    final_on = state_dir / "batch_on.final.jsonl"
    dx_on = state_dir / "dx_on.jsonl"
    final_on.write_text(
        json.dumps(
            {
                "id": "r3",
                "company": "EmailOnCo",
                "work_email": "ceo@emailon.io",
                "icp_score": 86,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    sp_on = repl.split_tg_and_direct_x_leads(final_on, dx_on)
    assert sp_on == {"tg_wa_kept": 0, "direct_x_added": 1, "dropped": 0}
    rows_on = [json.loads(ln) for ln in dx_on.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert rows_on[0]["channel_route"] == "warmbly_email"

    captured_sub_envs: list[dict[str, str]] = []

    def tracking_runner(cmd: list[str] | str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_sub_envs.append(dict(env))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res_on = repl.run_autonomous_replenish(
        conn,
        runner=tracking_runner,
        max_waves=1,
        budget_treg_balance_fn=lambda: 20.0,
        budget_monid_balance_fn=lambda: 10.0,
    )
    assert res_on["ok"] is True
    assert res_on["cold_email_enabled"] is True
    assert res_on["active_channels"] == [
        "telegram",
        "whatsapp_non_us",
        "x_sidecar",
        "warmbly_email",
    ]
    assert captured_sub_envs and all(
        e.get("CRMTG_COLD_EMAIL_ENABLED") == "1" for e in captured_sub_envs
    )
    last_summary = json.loads((state_dir / "last_run_summary.json").read_text(encoding="utf-8"))
    assert last_summary["cold_email_enabled"] is True
    assert last_summary["active_channels"] == [
        "telegram",
        "whatsapp_non_us",
        "x_sidecar",
        "warmbly_email",
    ]
    conn.close()


def test_maybe_enqueue_warmbly_backlog_blocks_live_enqueue_when_cold_email_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _state_dir = _setup_isolated_env(tmp_path, monkeypatch)
    sample_leads = [
        {"lead_id": 1, "email": "ceo@backlogbrand.io", "company": "BacklogBrand"}
    ]

    called: list[dict[str, Any]] = []

    def fake_enqueue(c: Any, leads: list[dict[str, Any]], *, campaign_id: str, dry_run: bool) -> dict[str, Any]:
        called.append({"leads": leads, "campaign_id": campaign_id, "dry_run": dry_run})
        return {"enqueued": len(leads), "dry_run": dry_run}

    # OFF by default -> blocks even explicit dry_run=False with 0 Warmbly calls
    blocked = repl.maybe_enqueue_warmbly_backlog(
        conn, sample_leads, campaign_id="dec_test", dry_run=False, enqueue_fn=fake_enqueue
    )
    assert blocked["skipped"] is True
    assert blocked["reason"] == "cold_email_disabled"
    assert blocked["cold_email_enabled"] is False
    assert blocked["enqueued"] == 0
    assert blocked["backlog_count"] == 1
    assert called == []

    # Also verify default bridge resolution never touches app.warmbly_bridge when OFF
    import app.warmbly_bridge as warmbly_bridge

    monkeypatch.setattr(
        warmbly_bridge,
        "enqueue_leads_to_warmbly",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Warmbly must not be called when OFF")),
    )
    blocked_default = repl.maybe_enqueue_warmbly_backlog(conn, sample_leads, dry_run=False)
    assert blocked_default["skipped"] is True
    assert blocked_default["reason"] == "cold_email_disabled"

    # Toggle ON -> delegates cleanly (defaulting to Rule 5 dry_run=True)
    monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", "1")
    allowed = repl.maybe_enqueue_warmbly_backlog(
        conn, sample_leads, campaign_id="feb_launch", enqueue_fn=fake_enqueue
    )
    assert allowed["cold_email_enabled"] is True
    assert allowed["enqueued"] == 1
    assert allowed["dry_run"] is True
    assert len(called) == 1
    assert called[0]["campaign_id"] == "feb_launch"
    assert called[0]["dry_run"] is True
    conn.close()


def test_email_backlog_excludes_stops_and_warmbly_dispatches_and_reports_treg_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, state_dir = _setup_isolated_env(tmp_path, monkeypatch)
    _configure_minimal_b2b_run(conn)
    ensure_warmbly_tables(conn)
    monkeypatch.setattr(
        repl,
        "emit_leadgen_daily_digest",
        lambda *a, **kw: {"daily_sent": False, "error": None},
    )

    now = utc_now()
    (state_dir / "direct_x_leads.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"email": "keep@backlog.io", "tg_bridge_attempted_at": now}),
                json.dumps({"email": "stopped@backlog.io", "tg_bridge_attempted_at": now}),
                json.dumps({"email": "sent@backlog.io", "tg_bridge_attempted_at": now}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (state_dir / "email_backlog.jsonl").write_text(
        json.dumps({"email": "extra@backlog.io"}) + "\n",
        encoding="utf-8",
    )
    conn.execute(
        """
        INSERT INTO global_channel_stops (email, source_channel, reason, created_at)
        VALUES ('stopped@backlog.io', 'email', 'unsubscribed', ?)
        """,
        (now,),
    )
    conn.execute(
        """
        INSERT INTO warmbly_dispatches (campaign_id, email, status, created_at, updated_at)
        VALUES ('old_camp', 'sent@backlog.io', 'enqueued', ?, ?)
        """,
        (now, now),
    )
    conn.commit()

    # Record starter December treg spend ($1.25) in enrichment_ledger
    budget_guard.record_enrichment_spend(
        conn,
        provider="treg",
        endpoint="treg.apollo.people.search",
        lead_key="dec_whale_1",
        cost_usd=1.25,
        hit=True,
    )

    res = repl.run_autonomous_replenish(
        conn,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
        max_waves=1,
        budget_treg_balance_fn=lambda: 12.75,
        budget_monid_balance_fn=lambda: 6.50,
    )
    assert res["ok"] is True
    assert res["email_backlog_count"] == 2  # keep@backlog.io + extra@backlog.io
    assert res["budget_state"]["spent_usd"] == 1.25
    assert res["budget_state"]["treg_spent_usd"] == 1.25
    assert res["budget_state"]["daily_cap_usd"] == 25.0
    assert res["budget_state"]["remaining_daily_cap_usd"] == 23.75
    assert res["budget_state"]["treg_balance_usd"] == 12.75
    conn.close()
