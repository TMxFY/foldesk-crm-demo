"""Wave C tests for orchestrator wiring, $25 cap, 14d zero-ROI deprioritization,
Strict Private-DM-Only pre-ingestion gate, verify.sh Gate AA, and proactive_audit Wave C hygiene.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import types
from typing import Any

import pytest

from app.db import as_dict, connect, init_db, utc_now
from app.leadgen_settings import (
    DEFAULT_LEADGEN_CONFIG,
    DEFAULT_WHALES_TG_STEPS,
    _normalize_config,
    evaluate_private_dm_candidate,
    get_leadgen_config,
    push_discovered_now,
    save_leadgen_config,
)
from app.outreach import create_campaign
from leadgen import vps_autonomous_replenish as repl
import scripts.proactive_audit as proactive_audit

WORKTREE_ROOT = Path(__file__).resolve().parent.parent


def _setup_isolated_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[sqlite3.Connection, Path, Path]:
    state_dir = tmp_path / "leadgen_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "leadgen_config.json"
    db_path = tmp_path / "crm_wave_c.db"
    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("CRMTG_DB_PATH", str(db_path))
    monkeypatch.setenv("RELAYFAST_API_KEY", "rk-test-wave-c")
    monkeypatch.delenv("CRMTG_SKIP_INLINE_FOLLOWER_GRAPH", raising=False)
    conn = connect(db_path)
    init_db(conn)
    return conn, state_dir, db_path


def _seed_whales_running(conn: sqlite3.Connection) -> dict[str, Any]:
    return create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=140,
        status="running",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=True,
        segment="whale",
        language="en",
    )


def _noop_runner(cmd: list[str] | str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def test_wave_c_leadgen_settings_budget_cap_sources_and_whales_invariants() -> None:
    expected_enr_keys = {
        "daily_budget_cap_usd",
        "per_lead_cap_usd",
        "super_whale_cap_usd",
        "contactout_verified_cap_usd",
        "super_whale_icp_min",
        "super_whale_pool_min_usd",
        "low_balance_warn_usd",
        "low_balance_stop_usd",
        "alert_chat_id",
    }
    assert set(DEFAULT_LEADGEN_CONFIG["enrichment"].keys()) == expected_enr_keys
    assert DEFAULT_LEADGEN_CONFIG["enrichment"]["daily_budget_cap_usd"] == 25.0

    b2b_sources = DEFAULT_LEADGEN_CONFIG["b2b"]["sources"]
    assert b2b_sources["dexscreener_boosts"] is False
    assert b2b_sources["rootdata_funded"] is False
    assert b2b_sources["treg_apollo"] is True
    assert b2b_sources["meta_ads"] is True
    assert b2b_sources["app_stores"] is True
    assert b2b_sources["tiktok_shop"] is True

    assert DEFAULT_LEADGEN_CONFIG["whales"]["mobile_enrich_min_icp"] == 85
    assert DEFAULT_LEADGEN_CONFIG["whales"]["paid_stars_enabled"] is False

    # Hard $0 Paid Stars invariant: even if caller attempts to enable paid_stars_enabled, it normalizes to False
    norm = _normalize_config(
        {"whales": {"mobile_enrich_min_icp": 88, "paid_stars_enabled": True}}
    )
    assert norm["whales"]["mobile_enrich_min_icp"] == 88
    assert norm["whales"]["paid_stars_enabled"] is False

    # Legacy restricted configs keep new Wave C veins disabled unless explicitly opted in
    restricted = _normalize_config(
        {"b2b": {"sources": {"meta_ads": False, "social_x_reddit": False, "yc_ph": True}}}
    )
    assert restricted["b2b"]["sources"]["dexscreener_boosts"] is False
    assert restricted["b2b"]["sources"]["rootdata_funded"] is False
    assert restricted["b2b"]["sources"]["treg_apollo"] is False


def test_wave_c_veins_parallel_dispatch_budget_guard_and_lazy_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, state_dir, _db_path = _setup_isolated_env(tmp_path, monkeypatch)
    _seed_whales_running(conn)

    cfg = get_leadgen_config(conn)
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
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
        "yc_ph": False,
        "tg_groups": False,
        "ofm_groups": False,
        "channel_graph": False,
        "tg_ad_spy": False,
        "tma_apps": False,
        "tg_catalog_discovery": False,
        "dexscreener_boosts": True,
        "rootdata_funded": True,
        "treg_apollo": True,
    }
    save_leadgen_config(conn, cfg)
    monkeypatch.setattr(
        repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False, "error": None}
    )

    calls: dict[str, dict[str, Any]] = {}

    def fake_dex(
        output_path: Path,
        seen_path: Path,
        *,
        limit: int = 40,
        min_liquidity_usd: float = 25000.0,
        min_volume_24h_usd: float = 15000.0,
        http_get_fn: Any = None,
    ) -> dict[str, Any]:
        calls["dex"] = {
            "output_path": Path(output_path),
            "seen_path": Path(seen_path),
            "limit": limit,
            "min_liquidity_usd": min_liquidity_usd,
            "min_volume_24h_usd": min_volume_24h_usd,
        }
        Path(output_path).write_text(
            json.dumps(
                {
                    "id": "dex:1",
                    "company": "AlphaDex",
                    "name": "Leo Chen",
                    "username": "leo_alphadex",
                    "website": "https://alphadex.io",
                    "lead_source": "dexscreener_boosts",
                    "segment": "whale",
                    "icp_score": 86,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return {"collected": 1, "skipped_rug": 0, "skipped_seen": 0, "output_path": str(output_path)}

    def fake_rootdata(
        output_path: Path,
        seen_path: Path,
        *,
        limit: int = 40,
        max_age_days: int = 30,
        min_raise_usd: float = 500000.0,
        http_get_fn: Any = None,
        http_post_fn: Any = None,
    ) -> dict[str, Any]:
        calls["rootdata"] = {
            "output_path": Path(output_path),
            "seen_path": Path(seen_path),
            "limit": limit,
            "max_age_days": max_age_days,
            "min_raise_usd": min_raise_usd,
        }
        Path(output_path).write_text(
            json.dumps(
                {
                    "id": "rd:1",
                    "company": "NovaAI Protocol",
                    "name": "Maya Patel",
                    "username": "maya_novaai",
                    "website": "https://novaai.xyz",
                    "lead_source": "rootdata_funded",
                    "segment": "whale",
                    "icp_score": 88,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return {
            "collected": 1,
            "sources_used": ["defillama"],
            "skipped_seen": 0,
            "skipped_old": 0,
            "output_path": str(output_path),
        }

    def fake_apollo(
        output_path: Path,
        seen_path: Path,
        *,
        limit: int = 40,
        verticals: Any = None,
        allow_paid: bool = True,
        treg_fn: Any = None,
        budget_guard_fn: Any = None,
        cost_record_fn: Any = None,
    ) -> dict[str, Any]:
        calls["apollo"] = {
            "output_path": Path(output_path),
            "seen_path": Path(seen_path),
            "limit": limit,
            "allow_paid": allow_paid,
            "has_guard": callable(budget_guard_fn),
            "has_cost_rec": callable(cost_record_fn),
        }
        Path(output_path).write_text(
            json.dumps(
                {
                    "id": "apollo:1",
                    "company": "GlowSkin D2C",
                    "name": "Sarah Brooks",
                    "username": "sarah_glowskin",
                    "website": "https://glowskin.co",
                    "lead_source": "treg_apollo",
                    "segment": "whale",
                    "icp_score": 91,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return {
            "collected": 1,
            "companies_found": 1,
            "people_enriched": 1,
            "cost_usd": 0.0286,
            "skipped_budget": False,
            "output_path": str(output_path),
        }

    res = repl.run_autonomous_replenish(
        conn,
        runner=_noop_runner,
        max_waves=1,
        web_discovery_workers=4,
        dexscreener_collector_fn=fake_dex,
        rootdata_collector_fn=fake_rootdata,
        treg_apollo_collector_fn=fake_apollo,
        budget_treg_balance_fn=lambda: 20.0,
        budget_monid_balance_fn=lambda: 10.0,
    )
    assert res["ok"] is True
    assert "dexscreener_boosts" in res["stages_run"]
    assert "rootdata_funded" in res["stages_run"]
    assert "treg_apollo" in res["stages_run"]
    assert res["per_source_counts"]["dexscreener_boosts"] == 1
    assert res["per_source_counts"]["rootdata_funded"] == 1
    assert res["per_source_counts"]["treg_apollo"] == 1
    assert calls["apollo"]["allow_paid"] is True
    assert calls["apollo"]["has_guard"] is True
    assert calls["apollo"]["has_cost_rec"] is True

    # Lazy import helpers resolve immediately once sibling modules are present
    fake_dex_mod = types.ModuleType("leadgen.dexscreener_leads")
    fake_dex_mod.collect_dexscreener_leads = fake_dex  # type: ignore[attr-defined]
    fake_rd_mod = types.ModuleType("leadgen.rootdata_leads")
    fake_rd_mod.collect_rootdata_leads = fake_rootdata  # type: ignore[attr-defined]
    fake_ap_mod = types.ModuleType("leadgen.treg_apollo_vein")
    fake_ap_mod.collect_treg_apollo_leads = fake_apollo  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "leadgen.dexscreener_leads", fake_dex_mod)
    monkeypatch.setitem(sys.modules, "leadgen.rootdata_leads", fake_rd_mod)
    monkeypatch.setitem(sys.modules, "leadgen.treg_apollo_vein", fake_ap_mod)
    assert repl._lazy_import_dexscreener_collector() is fake_dex
    assert repl._lazy_import_rootdata_collector() is fake_rootdata
    assert repl._lazy_import_treg_apollo_collector() is fake_apollo


def test_skip_inline_follower_graph_env_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _state_dir, _db_path = _setup_isolated_env(tmp_path, monkeypatch)
    _seed_whales_running(conn)

    cfg = get_leadgen_config(conn)
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
    cfg["b2b"]["limits"]["external_limit"] = 0
    cfg["b2b"]["sources"] = {
        "meta_ads": False,
        "social_x_reddit": False,
        "buyer_catalogs": False,
        "yc_ph": False,
        "tg_groups": False,
        "tma_apps": False,
        "tg_catalog_discovery": False,
        "follower_graph": True,
    }
    save_leadgen_config(conn, cfg)
    monkeypatch.setattr(
        repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False, "error": None}
    )

    seen_cmds: list[str] = []

    def tracking_runner(cmd: list[str] | str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(" ".join(str(x) for x in cmd) if isinstance(cmd, list) else str(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("CRMTG_SKIP_INLINE_FOLLOWER_GRAPH", "1")
    res_skip = repl.run_autonomous_replenish(
        conn,
        runner=tracking_runner,
        max_waves=1,
        budget_treg_balance_fn=lambda: 15.0,
        budget_monid_balance_fn=lambda: 15.0,
    )
    assert res_skip["ok"] is True
    assert "follower_graph" not in res_skip["stages_run"]
    assert "skipped_inline_follower_graph_async_timer" in res_skip["reasons"]
    assert not any("follower_graph_leads.py" in c for c in seen_cmds)

    monkeypatch.delenv("CRMTG_SKIP_INLINE_FOLLOWER_GRAPH", raising=False)
    res_run = repl.run_autonomous_replenish(
        conn,
        runner=tracking_runner,
        max_waves=1,
        budget_treg_balance_fn=lambda: 15.0,
        budget_monid_balance_fn=lambda: 15.0,
    )
    assert res_run["ok"] is True
    assert "follower_graph" in res_run["stages_run"]
    assert any("follower_graph_leads.py" in c for c in seen_cmds)


def test_14_day_zero_roi_auto_deprioritization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, state_dir, _db_path = _setup_isolated_env(tmp_path, monkeypatch)
    _seed_whales_running(conn)

    # Fresh DB must NOT falsely deprioritize any vein
    assert repl.compute_zero_roi_deprioritized_sources(conn, state_dir) == {}

    now_dt = datetime.now(timezone.utc)
    old_iso = (now_dt - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S")
    recent_iso = (now_dt - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")

    # Seed mature DB:
    # - facebook_groups: old lead 20d ago, 0 leads & 0 replies in last 14d -> MUST deprioritize
    # - yc_ph: old lead 20d ago, 0 new leads in last 14d, BUT 1 reply 2d ago -> MUST NOT deprioritize
    # - meta_ads: fresh lead 2d ago -> active & proves DB maturity
    conn.execute(
        "INSERT INTO leads (name, username, lead_source, status, created_at, updated_at) "
        "VALUES ('Old FB', 'old_fb_user', 'facebook_groups', 'new', ?, ?)",
        (old_iso, old_iso),
    )
    yc_lid = int(
        conn.execute(
            "INSERT INTO leads (name, username, lead_source, status, created_at, updated_at) "
            "VALUES ('Old YC Replied', 'old_yc_replied', 'yc_ph', 'talking', ?, ?)",
            (old_iso, recent_iso),
        ).lastrowid
    )
    conn.execute(
        "INSERT INTO leads (name, username, lead_source, status, created_at, updated_at) "
        "VALUES ('Fresh Meta', 'fresh_meta_lead', 'meta_ads', 'new', ?, ?)",
        (recent_iso, recent_iso),
    )
    camp_id = int(conn.execute("SELECT id FROM campaigns LIMIT 1").fetchone()[0])
    conn.execute(
        "INSERT INTO campaign_recipients (campaign_id, lead_id, username, status, current_step, created_at, updated_at) "
        "VALUES (?, ?, 'old_yc_replied', 'replied', 1, ?, ?)",
        (camp_id, yc_lid, old_iso, recent_iso),
    )
    conn.commit()

    dep = repl.compute_zero_roi_deprioritized_sources(conn, state_dir, now_utc=now_dt)
    assert "facebook_groups" in dep
    assert dep["facebook_groups"]["reason"] == "deprioritized_zero_roi_14d"
    assert "yc_ph" not in dep
    assert "meta_ads" not in dep

    # End-to-end inside run_autonomous_replenish: facebook_groups skipped & logged
    cfg = get_leadgen_config(conn)
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
    cfg["b2b"]["limits"]["external_limit"] = 0
    cfg["b2b"]["sources"] = {
        "meta_ads": False,
        "social_x_reddit": False,
        "buyer_catalogs": False,
        "yc_ph": True,
        "facebook_groups": True,
        "tg_groups": False,
        "tma_apps": False,
        "tg_catalog_discovery": False,
        "dexscreener_boosts": False,
        "rootdata_funded": False,
        "treg_apollo": False,
    }
    save_leadgen_config(conn, cfg)
    monkeypatch.setattr(
        repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False, "error": None}
    )

    res = repl.run_autonomous_replenish(
        conn,
        runner=_noop_runner,
        max_waves=1,
        budget_treg_balance_fn=lambda: 15.0,
        budget_monid_balance_fn=lambda: 15.0,
    )
    assert res["ok"] is True
    assert "facebook_groups" not in res["stages_run"]
    assert "yc_ph_leads" in res["stages_run"]
    assert "deprioritized_zero_roi_14d" in res["reasons"]
    assert "deprioritized_zero_roi_14d:facebook_groups" in res["reasons"]
    assert "facebook_groups" in res["deprioritized_sources"]


def test_strict_private_dm_only_pre_ingestion_gate_and_draft_rule5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, state_dir, _db_path = _setup_isolated_env(tmp_path, monkeypatch)

    # Unit checks on evaluate_private_dm_candidate
    assert evaluate_private_dm_candidate({"username": "PivexFundedOfficialCommunity"})[0] is False
    assert evaluate_private_dm_candidate({"username": "fundingtraders_official"})[0] is False
    assert evaluate_private_dm_candidate({"username": "helper_alerts_bot"})[0] is False
    assert evaluate_private_dm_candidate({"username": "t.me/+AbCdEfGh123"})[0] is False
    assert evaluate_private_dm_candidate({"username": "brand_xyz", "tg_entity_kind": "channel"})[0] is False
    assert evaluate_private_dm_candidate({"username": "brand_grp", "broadcast": True})[0] is False
    assert evaluate_private_dm_candidate(
        {"username": "nate_herk", "tg_handle_is_guessed": True}
    )[0] is False
    assert evaluate_private_dm_candidate(
        {"username": "ze_wang", "tg_bridge_match": "guessed_domain"}
    )[0] is False
    assert evaluate_private_dm_candidate(
        {"username": "alex_real", "tg_handle_verified": False}
    )[0] is False
    assert evaluate_private_dm_candidate({"username": "alex_real_founder"})[0] is True
    assert evaluate_private_dm_candidate(
        {"username": "alex_verified", "tg_handle_is_guessed": True, "tg_handle_verified": True}
    )[0] is True
    assert evaluate_private_dm_candidate({"phone": "+971501234567", "provider": "whatsapp"})[0] is True

    # Spy on ingest_discovered_leads inside ingest_v2_routed_leads: ONLY real human passes through!
    import app.mcp_server as mcp_server

    orig_handler = mcp_server.call_mcp_tool_handler
    seen_ingested_usernames: list[str] = []

    def spy_handler(c: sqlite3.Connection, tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "ingest_discovered_leads":
            for ld in args.get("leads") or []:
                seen_ingested_usernames.append(str(ld.get("username") or ""))
        return orig_handler(c, tool_name, args)

    monkeypatch.setattr(mcp_server, "call_mcp_tool_handler", spy_handler)

    mixed_batch = [
        {
            "name": "Pivex Community",
            "company": "Pivex Funded",
            "username": "PivexFundedOfficialCommunity",
            "website": "https://pivex.io",
            "category": "Prop Trading",
            "their_angle": "Funded trader accounts",
            "segment": "whale",
            "icp_score": 88,
        },
        {
            "name": "Acme Bot",
            "company": "Acme",
            "username": "acme_support_bot",
            "website": "https://acme.io",
            "category": "AI SaaS",
            "their_angle": "Video AI app",
            "segment": "whale",
            "icp_score": 85,
        },
        {
            "name": "Guessed Fake",
            "company": "FakeCo",
            "username": "nate_herk",
            "tg_handle_is_guessed": True,
            "website": "https://fakeco.io",
            "category": "AI SaaS",
            "their_angle": "Mobile video app",
            "segment": "whale",
            "icp_score": 86,
        },
        {
            "name": "Channel Entity",
            "company": "ChanCo",
            "username": "chanco_hq",
            "tg_entity_kind": "channel",
            "website": "https://chanco.io",
            "category": "Crypto / Web3",
            "their_angle": "DEX protocol",
            "segment": "whale",
            "icp_score": 87,
        },
        {
            "name": "Elena Founder",
            "company": "ScaleApp",
            "username": "elena_scaleapp",
            "tg_handle_verified": True,
            "website": "https://scaleapp.io",
            "category": "Consumer AI",
            "their_angle": "iOS video editor subscription app",
            "segment": "whale",
            "icp_score": 90,
        },
    ]
    ingest_res = repl.ingest_v2_routed_leads(conn, mixed_batch, auto_push=True)
    assert ingest_res["rejected_private_dm_gate"] == 4
    assert seen_ingested_usernames == ["elena_scaleapp"]

    # Rule 5: newly created campaign MUST start in 'draft'
    created_camp = as_dict(
        conn.execute("SELECT * FROM campaigns WHERE name = 'Whales EN — TG'").fetchone()
    )
    assert created_camp["status"] == "draft"

    # Also verify push_discovered_now rejects channel/bot/guessed handles before ingest_discovered_leads
    seen_ingested_usernames.clear()
    (state_dir / "discovered_leads.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "name": "Funding Traders",
                        "company": "FundingTraders",
                        "username": "fundingtraders_official",
                        "website": "https://fundingtraders.com",
                        "category": "Prop Trading",
                        "their_angle": "Prop trading firm scaling TikTok UGC",
                        "segment": "whale",
                        "icp_score": 88,
                    }
                ),
                json.dumps(
                    {
                        "name": "Guessed Whale",
                        "company": "GuessApp",
                        "username": "guess_ceo",
                        "tg_bridge_match": "heuristic_name",
                        "website": "https://guessapp.io",
                        "category": "AI SaaS",
                        "their_angle": "Consumer AI video app",
                        "segment": "whale",
                        "icp_score": 88,
                    }
                ),
                json.dumps(
                    {
                        "name": "Real Whale",
                        "company": "PulseAI",
                        "username": "marcus_pulseai",
                        "website": "https://pulseai.app",
                        "category": "Consumer AI",
                        "their_angle": "Subscription AI consumer mobile app",
                        "segment": "whale",
                        "icp_score": 90,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    push_res = push_discovered_now(conn)
    assert push_res["ok"] is True
    assert seen_ingested_usernames == ["marcus_pulseai"]


def _build_minimal_verify_sandbox(tmp_path: Path) -> Path:
    sb = tmp_path / "verify_sb"
    for rel in (
        "app/static",
        "leadgen",
        "tests",
        "scripts",
        "deploy/systemd",
        ".claude/skills/replica-design",
        ".claude/skills/replica-launch",
        "replica/design",
        "replica/launch",
    ):
        (sb / rel).mkdir(parents=True, exist_ok=True)
    shutil.copy2(WORKTREE_ROOT / "scripts" / "verify.sh", sb / "scripts" / "verify.sh")
    (sb / "scripts" / "verify.sh").chmod(0o755)
    (sb / "app" / "__init__.py").write_text("", encoding="utf-8")
    (sb / "app" / "static" / "app.js").write_text("const ok = 1;\n", encoding="utf-8")
    (sb / "leadgen" / "__init__.py").write_text("", encoding="utf-8")
    (sb / "leadgen" / "vps_autonomous_replenish.py").write_text(
        "import argparse\nif __name__ == '__main__': argparse.ArgumentParser().parse_args()\n",
        encoding="utf-8",
    )
    (sb / ".claude" / "skills" / "replica-design" / "contrast.py").write_text("pass\n", encoding="utf-8")
    (sb / ".claude" / "skills" / "replica-launch" / "listing.py").write_text("pass\n", encoding="utf-8")
    (sb / "replica" / "design" / "tokens.json").write_text("{}\n", encoding="utf-8")
    (sb / "replica" / "launch" / "listing.json").write_text("{}\n", encoding="utf-8")
    (sb / "deploy" / "systemd" / "clean.service").write_text(
        '[Service]\nEnvironment="CRMTG_VPS_RUNTIME=1"\n'
        'ExecStart=/opt/crmtg/.venv/bin/python -m leadgen.vps_autonomous_replenish\n',
        encoding="utf-8",
    )
    return sb


def _run_verify_fast(sb: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(sb / "scripts" / "verify.sh"), "--fast-checks-only"],
        cwd=str(sb),
        capture_output=True,
        text=True,
        check=False,
    )


def test_verify_sh_gate_aa_wave_c_sacred_invariants(tmp_path: Path) -> None:
    sb = _build_minimal_verify_sandbox(tmp_path)

    # Baseline clean sandbox passes
    clean_res = _run_verify_fast(sb)
    assert clean_res.returncode == 0, clean_res.stdout + clean_res.stderr

    # 1) Paid Stars hardcoded positive spend -> MUST FAIL
    (sb / "app" / "paid_stars_bad.py").write_text(
        "def send():\n    return call_tg(allow_paid_stars=25)\n",
        encoding="utf-8",
    )
    bad_stars = _run_verify_fast(sb)
    assert bad_stars.returncode == 1
    assert "allow_paid_stars" in bad_stars.stderr
    (sb / "app" / "paid_stars_bad.py").unlink()

    # 2) crmtg-follower-graph.service missing HOME=/root or .venv/bin PATH -> MUST FAIL
    fg_svc = sb / "deploy" / "systemd" / "crmtg-follower-graph.service"
    fg_svc.write_text(
        '[Service]\nEnvironment="CRMTG_VPS_RUNTIME=1"\n'
        'ExecStart=/opt/crmtg/.venv/bin/python -m leadgen.vps_autonomous_replenish\n',
        encoding="utf-8",
    )
    bad_fg = _run_verify_fast(sb)
    assert bad_fg.returncode == 1
    assert "HOME=/root" in bad_fg.stderr
    assert ".venv/bin" in bad_fg.stderr

    # Fix crmtg-follower-graph.service -> PASS
    fg_svc.write_text(
        '[Service]\nWorkingDirectory=/opt/crmtg\n'
        'Environment="HOME=/root"\n'
        'Environment="PATH=/opt/crmtg/.venv/bin:/usr/local/bin:/usr/bin:/bin"\n'
        'Environment="CRMTG_VPS_RUNTIME=1"\n'
        'ExecStart=/opt/crmtg/.venv/bin/python -m leadgen.vps_autonomous_replenish\n',
        encoding="utf-8",
    )
    assert _run_verify_fast(sb).returncode == 0

    # 3) Real merged app/whatsapp_gateway.py passes Gate H + Gate AA;
    #    regression missing 463 & reply_ratio -> MUST FAIL
    wa_real = (WORKTREE_ROOT / "app" / "whatsapp_gateway.py").read_text(encoding="utf-8")
    wa_gw = sb / "app" / "whatsapp_gateway.py"
    wa_gw.write_text(wa_real, encoding="utf-8")
    real_wa_ok = _run_verify_fast(sb)
    assert real_wa_ok.returncode == 0, real_wa_ok.stdout + real_wa_ok.stderr

    wa_gate_h_stub = (
        "class ProxySettings: pass\n"
        "CHAT_PRESENCE_COMPOSING = 'composing'\n"
        "QR_PREFIX = 'data:image/svg+xml;base64,'\n"
        "def is_on_whatsapp(phone): return True\n"
        "def send_chat_presence(chat, state): return state\n"
        "def apply_proxy(client, proxy): return proxy\n"
        "def is_us_cold_wa_blocked(phone):\n"
        "    return phone.startswith('+1'), '131049'\n"
    )
    wa_gw.write_text(wa_gate_h_stub, encoding="utf-8")
    bad_wa = _run_verify_fast(sb)
    assert bad_wa.returncode == 1
    assert "463" in bad_wa.stderr
    assert "reply-ratio" in bad_wa.stderr

    wa_gw.write_text(
        wa_gate_h_stub
        + "def handle_err(code):\n    return str(code) == '463'\n"
        + "def check_wa_reply_ratio_breaker():\n    return True\n",
        encoding="utf-8",
    )
    ok_wa = _run_verify_fast(sb)
    assert ok_wa.returncode == 0, ok_wa.stdout + ok_wa.stderr

    # 4) Updated app/main.py with bare TelegramClient(...) -> MUST FAIL
    wa_gw.unlink()
    main_py = sb / "app" / "main.py"
    main_py.write_text(
        "ROUTE = '/api/accounts/health-matrix'\n"
        "def api_health():\n    return {'icp_hygiene_ok': True, 'leadgen_ready': True}\n"
        "def connect_ro():\n    return TelegramClient('s.session', 123, 'hash')\n",
        encoding="utf-8",
    )
    bad_main = _run_verify_fast(sb)
    assert bad_main.returncode == 1
    assert "bare TelegramClient" in bad_main.stderr

    # Fix with fingerprint kwargs -> PASS
    main_py.write_text(
        "ROUTE = '/api/accounts/health-matrix'\n"
        "def api_health():\n    return {'icp_hygiene_ok': True, 'leadgen_ready': True}\n"
        "def connect_ro():\n"
        "    return TelegramClient('s.session', 123, 'hash', device_model='MacBook', system_version='14.5', app_version='4.16')\n",
        encoding="utf-8",
    )
    ok_main = _run_verify_fast(sb)
    assert ok_main.returncode == 0, ok_main.stdout + ok_main.stderr


def test_proactive_audit_wave_c_hygiene_flags_all_three_classes(tmp_path: Path) -> None:
    db_path = tmp_path / "wave_c_audit.db"
    conn = connect(db_path)
    try:
        init_db(conn)
        now = utc_now()
        cis_acc = int(
            conn.execute(
                "INSERT INTO accounts (phone, session_path, status, health, telegram_user_id, telegram_username, created_at, updated_at) "
                "VALUES ('+79161234567', 'cis.session', 'connected', 'active', 41001, 'cis_acc', ?, ?)",
                (now, now),
            ).lastrowid
        )
        tr_acc = int(
            conn.execute(
                "INSERT INTO accounts (phone, session_path, status, health, telegram_user_id, telegram_username, created_at, updated_at) "
                "VALUES ('+905321234567', 'tr.session', 'connected', 'active', 41002, 'tr_acc', ?, ?)",
                (now, now),
            ).lastrowid
        )
        en_camp = int(
            conn.execute(
                "INSERT INTO campaigns (name, account_id, account_ids_json, daily_limit, status, segment, language, created_at, updated_at) "
                "VALUES ('Whales EN — TG', ?, ?, 30, 'running', 'whale', 'en', ?, ?)",
                (cis_acc, json.dumps([cis_acc]), now, now),
            ).lastrowid
        )
        ru_camp = int(
            conn.execute(
                "INSERT INTO campaigns (name, account_id, account_ids_json, daily_limit, status, segment, language, created_at, updated_at) "
                "VALUES ('РФ-Эксперты', ?, ?, 20, 'draft', 'ru_expert', 'ru', ?, ?)",
                (cis_acc, json.dumps([cis_acc]), now, now),
            ).lastrowid
        )
        assert ru_camp > 0
        # (a) public channel & bot recipients in active current_step=0
        conn.execute(
            "INSERT INTO campaign_recipients (campaign_id, username, current_step, status, created_at, updated_at) "
            "VALUES (?, 'PivexFundedOfficialCommunity', 0, 'pending', ?, ?)",
            (en_camp, now, now),
        )
        conn.execute(
            "INSERT INTO campaign_recipients (campaign_id, username, current_step, status, created_at, updated_at) "
            "VALUES (?, 'crypto_news_bot', 0, 'pending', ?, ?)",
            (en_camp, now, now),
        )
        # (c) hot unreplied SLA breach (>15 min) vs fresh (<15 min)
        conn.execute("ALTER TABLE dialogs ADD COLUMN ai_intent TEXT")
        stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=22)).strftime("%Y-%m-%dT%H:%M:%S")
        fresh_ts = (datetime.now(timezone.utc) - timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%S")
        conn.execute(
            "INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, is_group, last_message_at, last_from_peer, ai_intent, created_at, updated_at) "
            "VALUES (?, 'user', 55001, 'hot_whale', 'Hot Whale', 0, ?, 1, 'pricing_question', ?, ?)",
            (tr_acc, stale_ts, now, now),
        )
        conn.execute(
            "INSERT INTO dialogs (account_id, peer_type, peer_id, username, title, is_group, last_message_at, last_from_peer, ai_intent, created_at, updated_at) "
            "VALUES (?, 'user', 55002, 'fresh_whale', 'Fresh Whale', 0, ?, 1, 'hot_positive', ?, ?)",
            (tr_acc, fresh_ts, now, now),
        )
        conn.commit()

        rep_default = proactive_audit.audit_wave_c_hygiene(conn)
        assert rep_default["ok"] is False
        assert rep_default["channel_or_bot_recipient_count"] == 2
        assert rep_default["cis_account_on_en_gcc_count"] == 0
        assert rep_default["hot_sla_breach_count"] == 1
        assert rep_default["hot_sla_breaches"][0]["username"] == "hot_whale"

        # Opt-in CIS block flags CIS account on EN/GCC campaign
        conn.execute(
            "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES (?, '1', ?)",
            (f"campaign_block_cis_sim:{en_camp}", now),
        )
        conn.commit()
        rep = proactive_audit.audit_wave_c_hygiene(conn)
        assert rep["ok"] is False
        assert rep["cis_account_on_en_gcc_count"] == 1
        assert rep["cis_accounts_on_en_gcc"][0]["campaign_id"] == en_camp

        # Clean up violations -> clean pass (default +7 CIS on EN remains allowed)
        conn.execute("DELETE FROM kv_settings WHERE key = ?", (f"campaign_block_cis_sim:{en_camp}",))
        conn.execute("DELETE FROM campaign_recipients WHERE campaign_id = ?", (en_camp,))
        conn.execute("UPDATE dialogs SET last_from_peer = 0 WHERE peer_id = 55001")
        conn.commit()

        rep_clean = proactive_audit.audit_wave_c_hygiene(conn)
        assert rep_clean["ok"] is True
        assert rep_clean["channel_or_bot_recipient_count"] == 0
        assert rep_clean["cis_account_on_en_gcc_count"] == 0
        assert rep_clean["hot_sla_breach_count"] == 0
    finally:
        conn.close()


def test_evaluate_private_dm_candidate_allows_bridge_verified_handles_rejects_unverified_and_bots() -> None:
    # Live-verified bridge handles pass even when originally discovered via bridge guessing
    assert evaluate_private_dm_candidate(
        {
            "username": "tarotflow_ceo",
            "tg_bridge_match": "x_handle_verified",
            "tg_handle_is_guessed": True,
        }
    )[0] is True
    assert evaluate_private_dm_candidate(
        {
            "username": "alex_bridge",
            "tg_handle_is_guessed": True,
            "username_verified": True,
        }
    )[0] is True
    assert evaluate_private_dm_candidate(
        {
            "username": "maya_mtproto",
            "is_guessed": True,
            "mtproto_verified": True,
        }
    )[0] is True
    assert evaluate_private_dm_candidate(
        {
            "username": "sam_custom",
            "tg_handle_is_guessed": True,
            "tme_verified": True,
        }
    )[0] is True

    # Unverified guesses and unrelated *_verified flags (email/blue badge) MUST stay rejected
    assert evaluate_private_dm_candidate(
        {"username": "nate_herk", "tg_handle_is_guessed": True}
    )[0] is False
    assert evaluate_private_dm_candidate(
        {
            "username": "nate_herk",
            "tg_handle_is_guessed": True,
            "tg_bridge_match": "x_founder_handle",
        }
    )[0] is False
    assert evaluate_private_dm_candidate(
        {
            "username": "nate_herk",
            "tg_handle_is_guessed": True,
            "email_verified": True,
        }
    )[0] is False
    assert evaluate_private_dm_candidate(
        {
            "username": "nate_herk",
            "tg_handle_is_guessed": True,
            "is_verified": True,
        }
    )[0] is False

    # Bots and channels MUST stay rejected even when verified flags are present
    assert evaluate_private_dm_candidate(
        {
            "username": "brand_helper_bot",
            "tg_handle_is_guessed": True,
            "tg_handle_verified": True,
        }
    )[0] is False
    assert evaluate_private_dm_candidate(
        {
            "username": "brand_human_like",
            "tg_handle_is_guessed": True,
            "tg_bridge_match": "x_handle_verified",
            "is_bot": True,
        }
    )[0] is False
    assert evaluate_private_dm_candidate(
        {
            "username": "brand_chan_like",
            "tg_handle_is_guessed": True,
            "tg_handle_verified": True,
            "tg_entity_kind": "channel",
        }
    )[0] is False


def test_evaluate_private_dm_candidate_accepts_confirmed_and_verified_bridge_tags() -> None:
    for confirmed_or_verified_tag in (
        "linkedin_handle_confirmed",
        "founder_handle_confirmed",
        "email_handle_confirmed",
        "instagram_handle_confirmed",
        "x_handle_verified",
        "founder_search_verified",
    ):
        ok, reason = evaluate_private_dm_candidate(
            {
                "username": "nina_growth_tg",
                "tg_handle_is_guessed": True,
                "tg_bridge_match": confirmed_or_verified_tag,
            }
        )
        assert ok is True, f"expected True for {confirmed_or_verified_tag}, got {(ok, reason)}"

    for unverified_or_raw_tag in (
        "",
        "unverified",
        "not_verified",
        "unconfirmed",
        "not_confirmed",
        "candidate",
        "heuristic",
        "heuristic_confirmed",
        "guessed_confirmed",
        "x_founder_handle",
        "raw",
        "_confirmed",
        "_verified",
    ):
        ok, reason = evaluate_private_dm_candidate(
            {
                "username": "nate_herk",
                "tg_handle_is_guessed": True,
                "tg_bridge_match": unverified_or_raw_tag,
            }
        )
        assert ok is False, f"expected False for {unverified_or_raw_tag!r}, got {(ok, reason)}"

    # Confirmed bridge tag must still reject bots and channels
    assert evaluate_private_dm_candidate(
        {
            "username": "nina_helper_bot",
            "tg_handle_is_guessed": True,
            "tg_bridge_match": "linkedin_handle_confirmed",
        }
    )[0] is False
    assert evaluate_private_dm_candidate(
        {
            "username": "nina_growth_tg",
            "tg_handle_is_guessed": True,
            "tg_bridge_match": "founder_handle_confirmed",
            "tg_entity_kind": "channel",
        }
    )[0] is False

    # Stale pre-MTProto soft tg_private_dm_verified=False is superseded once live MTProto verifies the user,
    # while unverified or hard-rejected tg_private_dm_verified=False stays strictly blocked.
    assert evaluate_private_dm_candidate(
        {
            "username": "nina_growth_tg",
            "tg_bridge_match": "linkedin_handle_confirmed",
            "tg_private_dm_verified": False,
            "tg_private_dm_reason": "unverified_guessed_handle",
            "tg_handle_verified": True,
            "tg_entity_kind": "user",
            "tg_handle_is_guessed": False,
        }
    )[0] is True
    assert evaluate_private_dm_candidate(
        {
            "username": "nina_growth_tg",
            "tg_private_dm_verified": False,
            "tg_private_dm_reason": "unverified_guessed_handle",
            "tg_handle_is_guessed": True,
        }
    )[0] is False
    assert evaluate_private_dm_candidate(
        {
            "username": "nina_growth_tg",
            "tg_private_dm_verified": False,
            "tg_private_dm_reason": "public_channel",
            "tg_handle_verified": True,
        }
    )[0] is False


def test_skip_inline_follower_graph_consumes_async_latest_jsonl_without_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, state_dir, _db_path = _setup_isolated_env(tmp_path, monkeypatch)
    _seed_whales_running(conn)

    cfg = get_leadgen_config(conn)
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
    cfg["b2b"]["limits"]["external_limit"] = 0
    cfg["b2b"]["sources"] = {
        "meta_ads": False,
        "social_x_reddit": False,
        "buyer_catalogs": False,
        "yc_ph": False,
        "tg_groups": False,
        "tma_apps": False,
        "tg_catalog_discovery": False,
        "dexscreener_boosts": False,
        "rootdata_funded": False,
        "treg_apollo": False,
        "follower_graph": True,
    }
    save_leadgen_config(conn, cfg)
    monkeypatch.setattr(
        repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False, "error": None}
    )
    monkeypatch.setenv("CRMTG_SKIP_INLINE_FOLLOWER_GRAPH", "1")

    fg_latest = state_dir / "follower_graph_latest.jsonl"
    fg_latest.write_text(
        json.dumps(
            {
                "id": "fg:async:1",
                "name": "Elena Async",
                "company": "ScaleClipAI",
                "username": "elena_scaleclip",
                "tg_handle_verified": True,
                "website": "https://scaleclip.ai",
                "category": "Consumer AI",
                "their_angle": "AI shorts SaaS scaling TikTok UGC",
                "segment": "whale",
                "lead_source": "follower_graph",
                "icp_score": 90,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    seen_curate_inputs: list[list[dict[str, Any]]] = []
    seen_cmds: list[str] = []

    def pipeline_runner(cmd: list[str] | str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        parts = list(cmd) if isinstance(cmd, list) else str(cmd).split()
        joined = " ".join(str(x) for x in parts)
        seen_cmds.append(joined)
        if "tg_curate.py" in joined:
            inp = Path(parts[parts.index("--input") + 1])
            outp = Path(parts[parts.index("--output") + 1])
            rows = [json.loads(ln) for ln in inp.read_text(encoding="utf-8").splitlines() if ln.strip()]
            seen_curate_inputs.append(rows)
            outp.write_text(inp.read_text(encoding="utf-8"), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res1 = repl.run_autonomous_replenish(
        conn,
        runner=pipeline_runner,
        max_waves=1,
        waterfall_enrich_fn=lambda r, **_kw: dict(r),
        budget_treg_balance_fn=lambda: 15.0,
        budget_monid_balance_fn=lambda: 15.0,
    )
    assert res1["ok"] is True
    assert "follower_graph" not in res1["stages_run"]
    assert not any("follower_graph_leads.py" in c for c in seen_cmds)
    assert "skipped_inline_follower_graph_async_timer" in res1["reasons"]
    assert "loaded_async_follower_graph_latest" in res1["reasons"]
    assert res1["async_follower_graph_loaded"] == 1
    assert res1["per_source_counts"]["follower_graph"] == 1
    assert len(seen_curate_inputs) == 1
    assert seen_curate_inputs[0][0]["username"] == "elena_scaleclip"
    assert res1["ingested_total"] >= 1

    # Second run with identical follower_graph_latest.jsonl does NOT re-consume already-processed row
    seen_curate_inputs.clear()
    res2 = repl.run_autonomous_replenish(
        conn,
        runner=pipeline_runner,
        max_waves=1,
        waterfall_enrich_fn=lambda r, **_kw: dict(r),
        budget_treg_balance_fn=lambda: 15.0,
        budget_monid_balance_fn=lambda: 15.0,
    )
    assert res2["ok"] is True
    assert res2["async_follower_graph_loaded"] == 0
    assert res2["per_source_counts"].get("follower_graph", 0) == 0
    assert seen_curate_inputs == []
    conn.close()


def test_source_roi_weights_scale_limits_and_deprioritize_low_roi_veins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _state_dir, _db_path = _setup_isolated_env(tmp_path, monkeypatch)
    camp = _seed_whales_running(conn)
    camp_id = int(camp["id"])
    now = utc_now()

    # Seed live DB funnel telemetry so get_source_roi_weights(conn) computes real RP100 weights:
    # 1) dexscreener_boosts: 5 contacted + 1 won deal ($3000) -> RP100=$60000 -> weight=2.0 (boost_high)
    for idx in range(5):
        st = "won" if idx == 0 else "contacted"
        amt = 3000.0 if idx == 0 else 0.0
        lid = int(
            conn.execute(
                "INSERT INTO leads (name, username, lead_source, status, amount, created_at, updated_at) "
                "VALUES (?, ?, 'dexscreener_boosts', ?, ?, ?, ?)",
                (f"DexLead{idx}", f"dex_lead_{idx}", st, amt, now, now),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO campaign_recipients (campaign_id, lead_id, username, status, current_step, last_sent_at, created_at, updated_at) "
            "VALUES (?, ?, ?, 'completed', 1, ?, ?, ?)",
            (camp_id, lid, f"dex_lead_{idx}", now, now, now),
        )

    # 2) rootdata_funded: 10 junk candidates, 0 positive/booked/won -> junk_rate=100% -> weight=0.25 (quarantine)
    for idx in range(10):
        lid = int(
            conn.execute(
                "INSERT INTO leads (name, username, lead_source, status, created_at, updated_at) "
                "VALUES (?, ?, 'rootdata_funded', 'junk', ?, ?)",
                (f"RdJunk{idx}", f"rd_junk_{idx}", now, now),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO campaign_recipients (campaign_id, lead_id, username, status, current_step, extra_json, created_at, updated_at) "
            "VALUES (?, ?, ?, 'failed', 0, '{\"is_junk\": true}', ?, ?)",
            (camp_id, lid, f"rd_junk_{idx}", now, now),
        )
    conn.commit()

    cfg = get_leadgen_config(conn)
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
    cfg["b2b"]["limits"]["external_limit"] = 0
    cfg["b2b"]["limits"]["dexscreener_limit"] = 40
    cfg["b2b"]["limits"]["rootdata_limit"] = 40
    cfg["b2b"]["limits"]["treg_apollo_limit"] = 40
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
        "yc_ph": False,
        "tg_groups": False,
        "ofm_groups": False,
        "channel_graph": False,
        "tg_ad_spy": False,
        "tma_apps": False,
        "tg_catalog_discovery": False,
        "follower_graph": False,
        "dexscreener_boosts": True,
        "rootdata_funded": True,
        "treg_apollo": True,
    }
    save_leadgen_config(conn, cfg)
    monkeypatch.setattr(
        repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False, "error": None}
    )

    seen_limits: dict[str, int] = {}

    def fake_dex(output_path: Path, seen_path: Path, *, limit: int = 40, **_kw: Any) -> dict[str, Any]:
        seen_limits["dexscreener_boosts"] = int(limit)
        return {"collected": 0}

    def fake_rd(output_path: Path, seen_path: Path, *, limit: int = 40, **_kw: Any) -> dict[str, Any]:
        seen_limits["rootdata_funded"] = int(limit)
        return {"collected": 0}

    def fake_ap(output_path: Path, seen_path: Path, *, limit: int = 40, **_kw: Any) -> dict[str, Any]:
        seen_limits["treg_apollo"] = int(limit)
        return {"collected": 0}

    res = repl.run_autonomous_replenish(
        conn,
        runner=_noop_runner,
        max_waves=1,
        web_discovery_workers=1,
        dexscreener_collector_fn=fake_dex,
        rootdata_collector_fn=fake_rd,
        treg_apollo_collector_fn=fake_ap,
        budget_treg_balance_fn=lambda: 20.0,
        budget_monid_balance_fn=lambda: 10.0,
    )
    assert res["ok"] is True
    assert res["source_roi_weights"]["dexscreener_boosts"] == 2.0
    assert res["source_roi_weights"]["rootdata_funded"] == 0.25
    # Boosted high-RP100 source scales 40 -> 80
    assert seen_limits["dexscreener_boosts"] == 80
    assert res["effective_source_limits"]["dexscreener_boosts"] == 80
    # Quarantine-weight junk source skipped completely
    assert "rootdata_funded" not in seen_limits
    assert "rootdata_funded" not in res["stages_run"]
    assert "roi_weight_deprioritized:rootdata_funded" in res["reasons"]
    assert "rootdata_funded" in res["deprioritized_sources"]
    # Neutral source keeps 40
    assert seen_limits["treg_apollo"] == 40
    conn.close()


def test_post_qualify_enqueues_tier1_whales_into_trojan_pending_approval_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _state_dir, _db_path = _setup_isolated_env(tmp_path, monkeypatch)
    _seed_whales_running(conn)

    cfg = get_leadgen_config(conn)
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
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
        "yc_ph": False,
        "tg_groups": False,
        "ofm_groups": False,
        "channel_graph": False,
        "tg_ad_spy": False,
        "tma_apps": False,
        "tg_catalog_discovery": False,
        "follower_graph": False,
        "dexscreener_boosts": False,
        "rootdata_funded": False,
        "treg_apollo": True,
    }
    save_leadgen_config(conn, cfg)
    monkeypatch.setattr(
        repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False, "error": None}
    )

    legacy_brand_str = "Creator" + "OS"
    batch_rows = [
        {
            "id": "t1:whale:1",
            "name": "Marcus Vance",
            "company": "ApexVideoAI",
            "username": "marcus_apexvideo",
            "tg_handle_verified": True,
            "website": "https://apexvideo.ai",
            "category": "Consumer AI",
            "their_angle": "Subscription AI video editor scaling TikTok UGC",
            "segment": "whale",
            "lead_source": "treg_apollo",
            "icp_score": 92,
        },
        {
            "id": "t1:low:2",
            "name": "Mid Founder",
            "company": "MidTierApp",
            "username": "mid_founder_ok",
            "tg_handle_verified": True,
            "website": "https://midtier.app",
            "category": "AI SaaS",
            "their_angle": "Small utility app",
            "segment": "whale",
            "lead_source": "treg_apollo",
            "icp_score": 82,
        },
        {
            "id": "t1:chan:3",
            "name": "Public Channel",
            "company": "PivexFunded",
            "username": "PivexFundedOfficialCommunity",
            "website": "https://pivex.io",
            "category": "Prop Trading",
            "their_angle": "Funded accounts",
            "segment": "whale",
            "lead_source": "treg_apollo",
            "icp_score": 95,
        },
        {
            "id": "t1:legacy:4",
            "name": "Legacy Brand",
            "company": "LegacyCo",
            "username": "legacy_ceo_ok",
            "tg_handle_verified": True,
            "website": "https://legacyco.io",
            "their_angle": f"Migrating off {legacy_brand_str}",
            "segment": "whale",
            "lead_source": "treg_apollo",
            "icp_score": 94,
        },
        {
            "id": "t1:meme:5",
            "name": "Meme Dev",
            "company": "PepeRocket",
            "username": "pepe_dev_ok",
            "tg_handle_verified": True,
            "website": "https://peperocket.fun",
            "category": "Memecoin",
            "their_angle": "Solana pump.fun memecoin launch",
            "segment": "whale",
            "lead_source": "dexscreener_boosts",
            "icp_score": 96,
        },
    ]

    def fake_apollo(output_path: Path, seen_path: Path, **_kw: Any) -> dict[str, Any]:
        Path(output_path).write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in batch_rows) + "\n",
            encoding="utf-8",
        )
        return {"collected": len(batch_rows)}

    def passthrough_runner(cmd: list[str] | str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        parts = list(cmd) if isinstance(cmd, list) else str(cmd).split()
        joined = " ".join(str(x) for x in parts)
        if any(s in joined for s in ("tg_enrich_leads.py", "tg_llm_qualify.py", "tg_curate.py")):
            inp = Path(parts[parts.index("--input") + 1])
            outp = Path(parts[parts.index("--output") + 1])
            if inp.is_file():
                outp.write_text(inp.read_text(encoding="utf-8"), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("CRMTG_ENABLE_COLD_TROJAN_DEMO", "1")
    res = repl.run_autonomous_replenish(
        conn,
        runner=passthrough_runner,
        max_waves=1,
        treg_apollo_collector_fn=fake_apollo,
        waterfall_enrich_fn=lambda r, **_kw: dict(r),
        budget_treg_balance_fn=lambda: 20.0,
        budget_monid_balance_fn=lambda: 10.0,
    )
    assert res["ok"] is True
    assert res["trojan_demo_queue"]["enqueued"] == 1

    queued_rows = [
        as_dict(r) for r in conn.execute("SELECT * FROM trojan_demo_queue ORDER BY id ASC").fetchall()
    ]
    assert len(queued_rows) == 1
    assert queued_rows[0]["company"] == "ApexVideoAI"
    assert queued_rows[0]["contact_handle"] == "marcus_apexvideo"
    assert queued_rows[0]["status"] == "pending"
    assert int(queued_rows[0]["auto_send"]) == 0
    assert queued_rows[0]["icp_score"] >= 88
    conn.close()


def test_post_qualify_skips_cold_trojan_auto_enqueue_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CRMTG_ENABLE_COLD_TROJAN_DEMO", raising=False)
    conn, _state_dir, _db_path = _setup_isolated_env(tmp_path, monkeypatch)
    _seed_whales_running(conn)

    cfg = get_leadgen_config(conn)
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
    cfg["b2b"]["limits"]["external_limit"] = 0
    cfg["b2b"]["sources"] = {k: False for k in cfg["b2b"]["sources"]}
    cfg["b2b"]["sources"]["treg_apollo"] = True
    save_leadgen_config(conn, cfg)
    monkeypatch.setattr(
        repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False, "error": None}
    )

    batch_rows = [
        {
            "id": "t1:whale:1",
            "name": "Marcus Vance",
            "company": "ApexVideoAI",
            "username": "marcus_apexvideo",
            "tg_handle_verified": True,
            "website": "https://apexvideo.ai",
            "category": "Consumer AI",
            "their_angle": "Subscription AI video editor scaling TikTok UGC",
            "segment": "whale",
            "lead_source": "treg_apollo",
            "icp_score": 92,
        }
    ]

    def fake_apollo(output_path: Path, seen_path: Path, **_kw: Any) -> dict[str, Any]:
        Path(output_path).write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in batch_rows) + "\n",
            encoding="utf-8",
        )
        return {"collected": len(batch_rows)}

    def passthrough_runner(cmd: list[str] | str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        parts = list(cmd) if isinstance(cmd, list) else str(cmd).split()
        joined = " ".join(str(x) for x in parts)
        if any(s in joined for s in ("tg_enrich_leads.py", "tg_llm_qualify.py", "tg_curate.py")):
            inp = Path(parts[parts.index("--input") + 1])
            outp = Path(parts[parts.index("--output") + 1])
            if inp.is_file():
                outp.write_text(inp.read_text(encoding="utf-8"), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res = repl.run_autonomous_replenish(
        conn,
        runner=passthrough_runner,
        max_waves=1,
        treg_apollo_collector_fn=fake_apollo,
        waterfall_enrich_fn=lambda r, **_kw: dict(r),
        budget_treg_balance_fn=lambda: 20.0,
        budget_monid_balance_fn=lambda: 10.0,
    )
    assert res["ok"] is True
    assert res["trojan_demo_queue"]["enqueued"] == 0
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trojan_demo_queue'"
    ).fetchone()
    if has_tbl:
        assert conn.execute("SELECT COUNT(*) FROM trojan_demo_queue").fetchone()[0] == 0
    conn.close()
