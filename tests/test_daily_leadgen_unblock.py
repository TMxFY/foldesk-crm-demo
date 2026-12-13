"""Tests for daily leadgen unblocking: TYPESAFE_ENABLED=0 and 84-group rotation."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


from app.db import connect, init_db
from app.leadgen_settings import DEFAULT_WHALES_TG_STEPS, get_leadgen_config, save_leadgen_config
from app.outreach import create_campaign
from leadgen import vps_autonomous_replenish as repl


def test_systemd_services_disable_typesafe_without_breaking_execstart() -> None:
    leadgen_svc = (ROOT / "deploy" / "systemd" / "crmtg-leadgen.service").read_text(encoding="utf-8")
    lines = [ln.strip() for ln in leadgen_svc.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert 'Environment="TYPESAFE_ENABLED=0"' in lines, "crmtg-leadgen.service missing TYPESAFE_ENABLED=0"
    assert 'Environment="CRMTG_VPS_RUNTIME=1"' in lines, "crmtg-leadgen.service missing CRMTG_VPS_RUNTIME=1"
    assert (
        "ExecStart=/opt/crmtg/.venv/bin/python -m leadgen.vps_autonomous_replenish --db /opt/crmtg/data/crm.db"
        in leadgen_svc
    )


def test_rotate_tg_groups_window_small_and_84_wraparound(tmp_path: Path) -> None:
    cursor_small = tmp_path / "cursor_small.json"
    small_15 = [f"small_g_{i}" for i in range(15)]
    assert repl._rotate_tg_groups_window(small_15, cursor_small, window_size=15) == small_15
    assert not cursor_small.exists()

    small_5 = ["a", "b", "c", "d", "e"]
    assert repl._rotate_tg_groups_window(small_5, cursor_small, window_size=15) == small_5

    cursor_84 = tmp_path / "tg_groups_rotation_cursor.json"
    groups_84 = [f"tier_s_group_{i:02d}" for i in range(84)]

    batches: list[list[str]] = []
    for _ in range(7):
        batches.append(repl._rotate_tg_groups_window(groups_84, cursor_84, window_size=15))

    assert all(len(b) == 15 for b in batches)
    # First 5 batches are completely disjoint covering 0..74
    first_75 = [g for b in batches[:5] for g in b]
    assert len(first_75) == 75
    assert len(set(first_75)) == 75
    assert first_75 == groups_84[:75]

    # Batch 6 finishes 75..83 and wraps cleanly to 00..05
    assert batches[5] == groups_84[75:84] + groups_84[0:6]
    # All 84 groups covered within 6 runs
    assert set(g for b in batches[:6] for g in b) == set(groups_84)
    # Batch 7 continues round 2 seamlessly from index 06
    assert batches[6] == groups_84[6:21]


def test_replenish_rotates_84_groups_and_propagates_typesafe_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "leadgen_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "leadgen_config.json"
    scraper_dir = tmp_path / "scraper_sessions"
    scraper_dir.mkdir(parents=True, exist_ok=True)
    primary_sess = scraper_dir / "main_ro.session"
    primary_sess.write_text("ro-session", encoding="utf-8")

    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("RELAYFAST_API_KEY", "rk-test-unblock")
    monkeypatch.setenv("SCRAPER_TG_SESSION", str(primary_sess))
    monkeypatch.setenv("SCRAPER_SESSIONS_DIR", str(scraper_dir))
    monkeypatch.setenv("TYPESAFE_ENABLED", "0")

    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=140,
        status="running",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=True,
    )

    cfg = get_leadgen_config(conn)
    cfg["enabled"] = True
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
    cfg["b2b"]["enabled"] = True
    cfg["b2b"]["tg_groups_new"] = [f"tier_s_{i:02d}" for i in range(84)]
    cfg["b2b"]["tg_groups_old"] = []
    for k in list(cfg["b2b"]["sources"].keys()):
        cfg["b2b"]["sources"][k] = k == "tg_groups"
    save_leadgen_config(conn, cfg)

    recorded: list[tuple[list[str], dict[str, str]]] = []

    def fake_runner(cmd, **kwargs):
        clist = [str(x) for x in cmd]
        env = dict(kwargs.get("env") or {})
        recorded.append((clist, env))
        joined = " ".join(clist)
        if "tg_scrape_posters.py" in joined and "--output" in clist:
            out_p = Path(clist[clist.index("--output") + 1])
            out_p.write_text(
                json.dumps(
                    {
                        "source": "tg_groups",
                        "username": "saas_founder_probe",
                        "name": "Alex Founder",
                        "company": "MetricPulse",
                        "website": "https://metricpulse.io",
                        "bio": "Founder @ MetricPulse B2B SaaS",
                        "role": "Founder",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        elif "tg_enrich_leads.py" in joined and "--output" in clist:
            inp_p = Path(clist[clist.index("--input") + 1])
            out_p = Path(clist[clist.index("--output") + 1])
            out_p.write_text(inp_p.read_text(encoding="utf-8"), encoding="utf-8")
        elif "tg_llm_qualify.py" in joined and "--output" in clist:
            out_p = Path(clist[clist.index("--output") + 1])
            out_p.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    repl.run_autonomous_replenish(
        conn,
        runner=fake_runner,
        scraper_session=primary_sess,
        scraper_sessions_dir=scraper_dir,
        max_waves=1,
    )
    scrape_1 = [c for c, _e in recorded if "tg_scrape_posters.py" in " ".join(c)]
    qual_envs = [e for c, e in recorded if "tg_llm_qualify.py" in " ".join(c)]
    assert len(scrape_1) == 1
    g1 = scrape_1[0][scrape_1[0].index("--groups") + 1].split(",")
    assert len(g1) == 15
    assert g1 == [f"tier_s_{i:02d}" for i in range(15)]
    assert qual_envs and qual_envs[0].get("TYPESAFE_ENABLED") == "0"

    recorded.clear()
    repl.run_autonomous_replenish(
        conn,
        runner=fake_runner,
        scraper_session=primary_sess,
        scraper_sessions_dir=scraper_dir,
        max_waves=1,
    )
    scrape_2 = [c for c, _e in recorded if "tg_scrape_posters.py" in " ".join(c)]
    g2 = scrape_2[0][scrape_2[0].index("--groups") + 1].split(",")
    assert len(g2) == 15
    assert g2 == [f"tier_s_{i:02d}" for i in range(15, 30)]
    assert not (set(g1) & set(g2))
    conn.close()



def test_audit_readiness_classifies_tg_campaign_from_name_even_with_wa_lead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.hygiene import audit_server_leadgen_readiness

    cfg_path = tmp_path / "leadgen_config.json"
    state_dir = tmp_path / "leadgen_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))

    conn = connect(tmp_path / "hygiene_tg_channel.db")
    init_db(conn)
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_enabled', '1', '2026-12-11T10:00:00')"
    )
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=140,
        status="paused",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=False,
    )
    tg_camp = create_campaign(
        conn,
        name="SoftUGC — Реанимация EN (TG)",
        daily_limit=80,
        status="running",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=True,
        segment="b2b",
        language="en",
        copy_profile="softugc_v3",
    )
    cur_lead = conn.execute(
        """
        INSERT INTO leads (username, name, company, provider, status, lead_source, created_at, updated_at)
        VALUES ('meta_tg_bridge_user', 'Mia', 'LumenSkin', 'whatsapp', 'new', 'meta_ads', '2026-12-11T10:00:00', '2026-12-11T10:00:00')
        """
    )
    lid = int(cur_lead.lastrowid)
    for idx in range(16):
        conn.execute(
            """
            INSERT INTO campaign_recipients (campaign_id, lead_id, username, name, company, status, current_step, created_at, updated_at)
            VALUES (?, ?, ?, 'Mia', 'LumenSkin', 'pending', 0, '2026-12-11T10:00:00', '2026-12-11T10:00:00')
            """,
            (int(tg_camp["id"]), lid if idx == 0 else None, f"meta_tg_bridge_user_{idx}"),
        )
    cfg = get_leadgen_config(conn)
    cfg["enabled"] = True
    cfg["b2b"]["enabled"] = True
    cfg["b2b"]["target_campaign_tg"] = "SoftUGC — Реанимация EN (TG)"
    save_leadgen_config(conn, cfg)

    readiness = audit_server_leadgen_readiness(conn, enforce_vps_checks=False)
    conn.close()
    reanim = next(c for c in readiness["campaigns"] if c["campaign_id"] == int(tg_camp["id"]))
    assert reanim["channel"] == "telegram"
    assert readiness["starvation_alert"] is False
    assert readiness["campaigns_starved"] == []


def test_ingest_v2_routed_leads_overwrites_legacy_copy_for_softugc_v3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from leadgen.outreach_copy import build_outreach_sequence

    cfg_path = tmp_path / "leadgen_config.json"
    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))

    conn = connect(tmp_path / "ingest_v3.db")
    init_db(conn)
    camp = create_campaign(
        conn,
        name="SoftUGC — Реанимация EN (TG)",
        daily_limit=80,
        status="running",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=True,
        segment="b2b",
        language="en",
        copy_profile="softugc_v3",
    )
    cfg = get_leadgen_config(conn)
    cfg["enabled"] = True
    cfg["auto_push_to_crm"] = True
    cfg["b2b"]["enabled"] = True
    cfg["b2b"]["target_campaign_tg"] = "SoftUGC — Реанимация EN (TG)"
    save_leadgen_config(conn, cfg)

    res = repl.ingest_v2_routed_leads(
        conn,
        [
            {
                "source": "meta_ads",
                "username": "fresh_d2c_founder",
                "name": "Liam Vance",
                "company": "VitalBeam",
                "website": "https://vitalbeam.co",
                "bio": "Founder at VitalBeam wellness",
                "first_touch": "Hello! Old legacy copy with 183.5M views and clippers. Worth exploring?",
                "followup_1": "Old step 2 with 183.5M",
                "followup_2": "Old step 3",
            }
        ],
        cfg=cfg,
        auto_push=True,
    )
    assert res["whales_ingested"] == 1
    rec = conn.execute(
        "SELECT campaign_id, step1_text, step2_text, step3_text FROM campaign_recipients WHERE username = 'fresh_d2c_founder'"
    ).fetchone()
    conn.close()
    assert rec is not None
    assert int(rec["campaign_id"]) == int(camp["id"])
    assert "SoftUGC" in rec["step1_text"]
    assert "2M+" in rec["step1_text"]
    assert "183.5M" not in rec["step1_text"]
    assert "Worth exploring?" not in rec["step1_text"]
    assert "183.5M" not in rec["step2_text"]
    assert "Old step 2" not in rec["step2_text"]
    assert "Old step 3" not in rec["step3_text"]

    agency_seq = build_outreach_sequence(
        {
            "name": "Anna",
            "company": "ScaleStudio",
            "bio": "Marketing agency helping ecom clients scale paid social",
        },
        copy_profile="softugc_v3",
        segment="b2b",
        language="en",
    )
    assert "white-label" in agency_seq.step1_text.lower()
    assert "client" in agency_seq.step2_text.lower() or "white-label" in agency_seq.step2_text.lower()

