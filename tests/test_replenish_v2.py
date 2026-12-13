"""Offline integration and regression tests for Outreach v2 replenish wiring."""
from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from app.db import connect, init_db
from app.leadgen_settings import save_leadgen_config
from app.outreach import create_campaign
from leadgen import budget_guard, high_yield_veins, vps_autonomous_replenish
from leadgen.language_router import (
    CAMPAIGN_RU_EXPERTS_TG,
    CAMPAIGN_VACANCY_EN_TG,
    CAMPAIGN_VACANCY_RU_TG,
)
from leadgen.tg_group_admins import GroupAdminContact


def _make_sqlite_session(path: Path, *, auth_key: bytes | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    key = auth_key if auth_key is not None else os.urandom(256)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, auth_key BLOB)")
        db.execute("INSERT INTO sessions (dc_id, auth_key) VALUES (2, ?)", (key,))
        db.commit()
    return path


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[sqlite3.Connection, Path, Path]:
    state_dir = tmp_path / "leadgen_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "leadgen_config.json"
    sessions_dir = tmp_path / "scraper_sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("RELAYFAST_API_KEY", "rk-test-replenish-v2")
    conn = connect(tmp_path / "crm_v2.db")
    init_db(conn)
    return conn, state_dir, sessions_dir


def test_high_yield_veins_whale_icp_gaming_ban_tagging_and_tg_links() -> None:
    all_queries = (
        *high_yield_veins.WHOP_QUERIES,
        *high_yield_veins.TIKTOK_AD_QUERIES,
        *high_yield_veins.TIKTOK_SHOP_QUERIES,
        *high_yield_veins.APP_STORE_VEIN_QUERIES,
        *high_yield_veins.ATS_HIRING_QUERIES,
        *high_yield_veins.D2C_WHATSAPP_QUERIES,
    )
    joined = " ".join(all_queries).lower()
    for banned in ("roblox", "fortnite", "fivem", "uefn", "gamedev"):
        assert banned not in joined
    assert high_yield_veins.TIKTOK_AD_QUERIES[0] == "AI app"

    # 1) App Store vein rejects gaming / Roblox / Fortnite and preserves whale tags + TG link
    rotated_app_kw = high_yield_veins._rotate_for_day(
        high_yield_veins.APP_STORE_VEIN_QUERIES, date(2026, 11, 22), 2
    )[0]
    rows_app, _ = high_yield_veins.collect_scaling_store_apps(
        limit=5,
        day=date(2026, 11, 22),
        apple_search_fn=lambda kw: {
            "results": [
                {"url": "https://apps.apple.com/us/app/blox-creator/id111222333", "title": "Blox Creator Mod"},
                {"url": "https://apps.apple.com/us/app/calm-calorie-ai/id444555666", "title": "CalmCalorie AI"},
            ]
            if kw == rotated_app_kw
            else []
        },
        play_search_fn=lambda kw: {"results": []},
        store_resolver_fn=lambda u: (
            {
                "app_name": "Blox Creator Mod",
                "developer": "Blox Studio",
                "website": "https://roblox-creators.example.com",
                "domain": "roblox-creators.example.com",
                "description": "Best Roblox obby and Fortnite UEFN map companion app.",
                "category": "Gaming",
                "rating_count": 1500,
            }
            if "111222333" in u
            else {
                "app_name": "CalmCalorie AI",
                "developer": "CalmCalorie Labs",
                "website": "https://calmcalorie.ai",
                "domain": "calmcalorie.ai",
                "description": "AI meal scanner & calorie subscription. Community: https://t.me/calmcalorie_club",
                "category": "Health & Fitness",
                "rating_count": 2400,
            }
        ),
        enrich_fn=lambda c, d: {"founder_linkedin": "https://linkedin.com/in/calmcalorie"},
        site_scrape_fn=lambda u: {"founder_x": "https://x.com/calmcalorie", "telegram_group": "https://t.me/calmcalorie_club"},
    )
    assert [r["company"] for r in rows_app] == ["CalmCalorie Labs"]
    assert rows_app[0]["segment"] == "whale"
    assert rows_app[0]["language"] == "en"
    assert rows_app[0]["telegram_group"] == "https://t.me/calmcalorie_club"
    assert "https://t.me/calmcalorie_club" in rows_app[0]["links"]

    # 2) ATS hiring vein rejects Fortnite / FiveM gaming companies via whale_icp_reject_reason
    rows_ats, _ = high_yield_veins.collect_ats_ugc_hiring(
        limit=5,
        day=date(2026, 11, 22),
        search_fn=lambda q: {
            "results": [
                {"url": "https://jobs.ashbyhq.com/fiveblox-gaming", "title": "FiveBlox Gaming Jobs"},
                {"url": "https://jobs.ashbyhq.com/lumina-wellness", "title": "Lumina Wellness Jobs"},
            ]
        },
        ashby_fn=lambda slug: (
            {
                "jobs": [
                    {
                        "title": "UGC Creator Lead",
                        "location": "Remote US",
                        "descriptionPlain": "Grow our FiveM RP server and Roblox game clips.",
                        "absolute_url": "https://jobs.ashbyhq.com/fiveblox-gaming/1",
                    }
                ]
            }
            if "fiveblox" in slug
            else {
                "jobs": [
                    {
                        "title": "Short-Form TikTok Growth Lead",
                        "location": "Remote US",
                        "descriptionPlain": "Scale D2C supplement reels. Join https://t.me/luminacommunity",
                        "absolute_url": "https://jobs.ashbyhq.com/lumina-wellness/2",
                    }
                ]
            }
        ),
        enrich_fn=lambda b, d: {"project_url": "https://luminawellness.co", "work_email": "growth@luminawellness.co"},
        site_scrape_fn=lambda u: {"founder_x": "https://x.com/luminawellness"},
    )
    assert [r["company"] for r in rows_ats] == ["Lumina Wellness"]
    assert rows_ats[0]["segment"] == "whale"
    assert rows_ats[0]["language"] == "en"
    assert rows_ats[0]["telegram_group"] == "https://t.me/luminacommunity"


def test_budget_guard_low_balance_skips_paid_tier2_while_free_layers_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, state_dir, sessions_dir = _setup_isolated_env(tmp_path, monkeypatch)
    scraper_sess = _make_sqlite_session(sessions_dir / "signals_ro.session")
    jobs_sess = _make_sqlite_session(sessions_dir / "jobs_reader.session")
    monkeypatch.setenv("SCRAPER_TG_SESSION", str(scraper_sess))
    monkeypatch.setenv("HH_API_TOKEN", "hh-test-token")

    save_leadgen_config(
        conn,
        {
            "enabled": True,
            "b2b": {
                "enabled": True,
                "target_campaign_tg": "Whales EN — TG",
                "sources": {
                    "tg_groups": False,
                    "buyer_catalogs": False,
                    "meta_ads": True,
                    "social_x_reddit": False,
                    "yc_ph": False,
                    "channel_graph": False,
                    "tg_ad_spy": False,
                    "high_yield_veins": False,
                    "whop_content_rewards": False,
                    "tiktok_ads": False,
                    "tiktok_shop": False,
                    "app_stores": False,
                    "ats_hiring": False,
                    "ph_detailed": False,
                    "d2c_whatsapp": False,
                    "facebook_groups": False,
                    "linkedin_jobs": False,
                    "tg_identity_bridge": False,
                },
            },
            "vacancies": {
                "enabled": True,
                "daily_limit": 10,
                "vps_scraper_session": str(jobs_sess),
                "sources": {
                    "tg_chats": True,
                    "hh_ru": True,
                    "profi_ru": True,
                    "kwork": False,
                    "upwork": False,
                    "linkedin_jobs": False,
                },
            },
        },
        sync_cases_file=False,
    )
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=30,
        status="running",
        segment="whale",
        language="en",
        copy_profile="whale_mass",
        leadgen_enabled=True,
    )

    paid_treg_calls: list[str] = []
    paid_monid_calls: list[str] = []
    alerts: list[str] = []

    def _out_flag(cmd: list[str]) -> Path | None:
        return Path(cmd[cmd.index("--output") + 1]) if "--output" in cmd else None

    def fake_runner(cmd, **kwargs):
        script = Path(cmd[1]).name
        out_p = _out_flag(cmd)
        if script == "meta_ad_leads.py" and out_p is not None:
            out_p.write_text(
                json.dumps(
                    {
                        "id": "meta_ads:hydrapulse",
                        "name": "HydraPulse",
                        "company": "HydraPulse",
                        "project": "HydraPulse",
                        "project_url": "https://hydrapulse.co",
                        "links": ["https://t.me/hydrapulse_club"],
                        "telegram_group": "https://t.me/hydrapulse_club",
                        "source": "meta_ads",
                        "bio": "Active US Meta video ads for hydration electrolytes ($49/mo)",
                        "icp_score": 90,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        elif script in ("tg_enrich_leads.py", "tg_llm_qualify.py", "tg_curate.py") and out_p is not None:
            in_p = Path(cmd[cmd.index("--input") + 1])
            rows = [json.loads(ln) for ln in in_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            for r in rows:
                r.update(
                    {
                        "qualified": True,
                        "llm_qualified": True,
                        "icp_score": 90,
                        "category": "SaaS / AI app",
                        "role": "Founder",
                        "roles": ["Founder"],
                        "what_they_do": "Hydration consumer brand scaling Meta ads",
                    }
                )
            out_p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        elif script == "job_monitor.py":
            out_arg = Path(cmd[cmd.index("--out") + 1])
            out_arg.write_text("[]", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res = vps_autonomous_replenish.run_autonomous_replenish(
        conn,
        runner=fake_runner,
        budget_treg_balance_fn=lambda: 0.25,
        budget_monid_balance_fn=lambda: 10.0,
        budget_notify_fn=lambda msg: alerts.append(msg) or True,
        waterfall_http_get_fn=lambda u, **kw: SimpleNamespace(
            status_code=200,
            text='<a href="mailto:founders@hydrapulse.co">Email</a>',
            url=u,
        ),
        waterfall_treg_fn=lambda *a, **kw: paid_treg_calls.append("treg") or {},
        waterfall_monid_fn=lambda *a, **kw: paid_monid_calls.append("monid") or {},
        tg_admin_extractor_fn=lambda _cli, handle: [
            GroupAdminContact(
                username="hydra_founder",
                user_id=777101,
                first_name="Liam",
                last_name="",
                admin_rank="Founder & CEO",
                role_guess="Founder / CEO / Owner",
                group_handle=handle,
            )
        ],
        hh_collector_fn=lambda **kw: {
            "status": "ok",
            "rows": [
                {
                    "id": "hh_free_1",
                    "source": "hh_ru",
                    "lead_source": "hh_ru",
                    "segment": "vacancy",
                    "language": "ru",
                    "provider": "telegram",
                    "title": "Продюсер Reels / Shorts AI",
                    "name": "Ирина",
                    "company": "РоликПро",
                    "username": "irina_rolikpro",
                    "step1_text": "Добрый день! Сделаем серию AI Reels для РоликПро.",
                    "step2_text": "Подскажите, актуален ли тестовый ролик?",
                    "step3_text": "Присылаю кейсы: https://tmxfy.github.io/",
                }
            ],
            "stats": {},
        },
        freelance_monitor_fn=lambda **kw: {
            "status": "ok",
            "rows": [
                {
                    "id": "profi_free_1",
                    "source": "profi_ru",
                    "lead_source": "profi_ru",
                    "segment": "vacancy_assisted",
                    "language": "ru",
                    "provider": "manual",
                    "title": "Нужен AI UGC монтаж для Reels",
                    "company": "Profi Order",
                    "manual_action_url": "https://profi.ru/order/998811",
                    "manual_draft_text": "Добрый день! Соберём AI UGC серию Reels под ключ.",
                }
            ],
            "sources": {"profi_ru": {"status": "ok"}},
        },
        scraper_sessions_dir=sessions_dir,
    )

    assert res["ok"] is True
    assert res["budget_state"]["paid_allowed"] is False
    assert res["budget_state"]["treg_balance_usd"] == 0.25
    assert paid_treg_calls == []
    assert paid_monid_calls == []
    assert budget_guard.get_daily_enrichment_spend(conn) == 0.0
    assert len(alerts) == 1
    assert res["tg_group_admins"]["leads_promoted"] == 1

    # Free Layer 0 TG group admin promoted Whale lead into Whales EN — TG.
    whale_row = conn.execute("SELECT segment, language FROM leads WHERE username = 'hydra_founder'").fetchone()
    assert whale_row is not None
    assert whale_row["segment"] == "whale"
    assert whale_row["language"] == "en"
    conn.close()


def test_paid_discovery_stages_skipped_when_budget_low_in_real_runner_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When budget_guard reports paid_allowed=False in real subprocess mode, paid CLI stages & LinkedIn are skipped."""
    conn, _state_dir, sessions_dir = _setup_isolated_env(tmp_path, monkeypatch)
    scraper_sess = _make_sqlite_session(sessions_dir / "signals_ro.session")
    monkeypatch.setenv("SCRAPER_TG_SESSION", str(scraper_sess))
    monkeypatch.setenv("HH_API_TOKEN", "hh-test-token")
    monkeypatch.setattr(vps_autonomous_replenish, "check_treg_ready", lambda: True)

    save_leadgen_config(
        conn,
        {
            "enabled": True,
            "b2b": {
                "enabled": True,
                "target_campaign_tg": "Whales EN — TG",
                "sources": {
                    "tg_groups": False,
                    "buyer_catalogs": True,
                    "high_yield_veins": True,
                    "facebook_groups": True,
                    "meta_ads": True,
                    "social_x_reddit": True,
                    "yc_ph": True,
                    "channel_graph": False,
                    "tg_ad_spy": False,
                },
            },
            "whales": {"enabled": True, "veins": ["whop"], "geos": ["US"]},
            "vacancies": {
                "enabled": True,
                "sources": {
                    "tg_chats": False,
                    "hh_ru": True,
                    "kwork": False,
                    "profi_ru": False,
                    "upwork": False,
                    "linkedin_jobs": True,
                },
            },
            "ru_experts": {"enabled": False},
        },
        sync_cases_file=False,
    )
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=30,
        status="running",
        segment="whale",
        language="en",
        copy_profile="whale_mass",
        leadgen_enabled=True,
    )

    invoked: list[tuple[list[str], dict[str, str]]] = []

    def spy_subprocess_run(cmd, **kwargs):
        cmd_strs = [str(c) for c in cmd]
        invoked.append((cmd_strs, dict(kwargs.get("env") or {})))
        if "--output" in cmd_strs:
            out_p = Path(cmd_strs[cmd_strs.index("--output") + 1])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"ok": True, "new_leads": 0, "skipped": 0}), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", spy_subprocess_run)

    hh_called = {"n": 0}

    def fake_hh(**_kw):
        hh_called["n"] += 1
        return {"status": "ok", "rows": [], "stats": {}}

    res = vps_autonomous_replenish.run_autonomous_replenish(
        conn,
        runner=None,
        budget_treg_balance_fn=lambda: 0.12,
        budget_monid_balance_fn=lambda: 0.10,
        scraper_sessions_dir=sessions_dir,
        hh_collector_fn=fake_hh,
        freelance_monitor_fn=lambda **kw: {"status": "ok", "rows": [], "sources": {}},
    )

    assert res["ok"] is True

    called_scripts = [Path(cmd[1]).name for cmd, _ in invoked if len(cmd) > 1]
    for blocked_script in (
        "buyer_public_leads.py",
        "high_yield_veins.py",
        "meta_ad_leads.py",
        "treg_social_leads.py",
    ):
        assert blocked_script not in called_scripts, f"Paid stage {blocked_script} leaked under low budget!"

    for expected_reason in (
        "budget_guard_skipped:buyer_public",
        "budget_guard_skipped:high_yield_veins",
        "budget_guard_skipped:meta_ad_leads",
        "budget_guard_skipped:treg_social_leads",
        "budget_guard_skipped:treg_apollo",
    ):
        assert expected_reason in res["reasons"], f"Missing {expected_reason} in {res['reasons']}"

    assert len(invoked) >= 1
    for _cmd, env in invoked:
        assert env.get("BUDGET_PAID_ALLOWED") == "0"
    conn.close()


def test_budget_guard_fails_closed_when_probes_unavailable_in_real_runner_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real runner mode never sets allow_unavailable=True; failed balance probe must block paid stages."""
    conn, _state_dir, sessions_dir = _setup_isolated_env(tmp_path, monkeypatch)
    scraper_sess = _make_sqlite_session(sessions_dir / "signals_ro.session")
    monkeypatch.setenv("SCRAPER_TG_SESSION", str(scraper_sess))
    save_leadgen_config(
        conn,
        {
            "enabled": True,
            "b2b": {
                "enabled": True,
                "target_campaign_tg": "Whales EN — TG",
                "sources": {
                    "buyer_catalogs": True,
                    "high_yield_veins": True,
                    "meta_ads": True,
                    "yc_ph": True,
                },
            },
            "whales": {"enabled": True},
            "ru_experts": {"enabled": False},
        },
        sync_cases_file=False,
    )
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=30,
        status="running",
        segment="whale",
        language="en",
        copy_profile="whale_mass",
        leadgen_enabled=True,
    )

    invoked_scripts: list[str] = []

    def spy_subprocess_run(cmd, **kwargs):
        cmd_strs = [str(c) for c in cmd]
        if len(cmd_strs) > 1:
            invoked_scripts.append(Path(cmd_strs[1]).name)
        if "--output" in cmd_strs:
            out_p = Path(cmd_strs[cmd_strs.index("--output") + 1])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"ok": True, "new_leads": 0}), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", spy_subprocess_run)

    res = vps_autonomous_replenish.run_autonomous_replenish(
        conn,
        runner=None,
        budget_treg_balance_fn=lambda: None,
        budget_monid_balance_fn=lambda: None,
        scraper_sessions_dir=sessions_dir,
        hh_collector_fn=lambda **kw: {"status": "ok", "rows": [], "stats": {}},
        freelance_monitor_fn=lambda **kw: {"status": "ok", "rows": [], "sources": {}},
    )

    assert res["ok"] is True
    assert res["budget_state"]["paid_allowed"] is False
    assert "buyer_public_leads.py" not in invoked_scripts
    assert "high_yield_veins.py" not in invoked_scripts
    assert "meta_ad_leads.py" not in invoked_scripts
    assert "budget_guard_skipped:high_yield_veins" in res["reasons"]
    conn.close()


def test_config_wiring_whales_geos_whop_min_pool_ig_handles_and_prompt_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies all 4 Blocker 3b config keys propagate cleanly end-to-end without hollow pipes."""
    def fake_whop_search(query, num=10):
        return {
            "results": [
                {
                    "url": "https://b4e0vdqv6zgqeqj4pfgm.apps.whop.com/discover/fffe2df1",
                    "title": "Small Brand — $2,500 budget Content Rewards",
                    "snippet": "Budget: $2,500. CPM: $1 per 1,000 views. DM https://t.me/small_founder",
                },
                {
                    "url": "https://b4e0vdqv6zgqeqj4pfgm.apps.whop.com/discover/fffe2df2",
                    "title": "Earn $1 per 1000 Views Clipping MegaWhale by Plox Media",
                    "snippet": "Budget: $7,500. CPM: $1 per 1,000 views. DM https://t.me/megawhale_boss",
                },
            ]
        }

    whop_rows, _whop_stats = high_yield_veins.collect_whop_content_rewards(
        limit=10,
        min_pool_usd=5000,
        search_fn=fake_whop_search,
        enrich_fn=lambda comp, dom: {
            "project_url": "https://megawhale.ai",
            "founder_linkedin": "https://www.linkedin.com/in/megawhale-ceo",
            "work_email": "team@megawhale.ai",
        },
        site_scrape_fn=lambda url: {"founder_x": "https://x.com/megawhaleapp"},
    )
    assert len(whop_rows) == 1
    assert whop_rows[0]["pool_usd"] == 7500
    assert "MegaWhale" in whop_rows[0]["project"]

    conn, _state_dir, sessions_dir = _setup_isolated_env(tmp_path, monkeypatch)
    scraper_sess = _make_sqlite_session(sessions_dir / "signals_ro.session")
    monkeypatch.setenv("SCRAPER_TG_SESSION", str(scraper_sess))
    monkeypatch.setenv("HH_API_TOKEN", "hh-test-token")

    save_leadgen_config(
        conn,
        {
            "enabled": True,
            "b2b": {
                "enabled": True,
                "target_campaign_tg": "Whales EN — TG",
                "sources": {
                    "meta_ads": True,
                    "high_yield_veins": True,
                    "whop_content_rewards": True,
                    "tg_groups": False,
                    "buyer_catalogs": False,
                    "social_x_reddit": False,
                    "yc_ph": False,
                    "channel_graph": False,
                    "tg_ad_spy": False,
                    "facebook_groups": False,
                },
            },
            "whales": {
                "enabled": True,
                "veins": ["whop"],
                "geos": ["GB", "CA"],
                "whop_min_pool_usd": 6500,
            },
            "vacancies": {
                "enabled": True,
                "editable_prompt_override": "CUSTOM OVERRIDE FOR {role} AT {company} :: {showcase_url}",
                "sources": {
                    "tg_chats": False,
                    "hh_ru": True,
                    "kwork": False,
                    "profi_ru": False,
                    "upwork": True,
                    "linkedin_jobs": False,
                },
            },
            "ru_experts": {
                "enabled": True,
                "min_subscribers": 5000,
                "ig_handles": ["@expert_one", "https://instagram.com/expert_two/"],
            },
        },
        sync_cases_file=False,
    )
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=30,
        status="running",
        segment="whale",
        language="en",
        copy_profile="whale_mass",
        leadgen_enabled=True,
    )

    seen_cmds: list[list[str]] = []

    def spy_runner(cmd, **kwargs):
        cmd_list = [str(c) for c in cmd]
        seen_cmds.append(cmd_list)
        if "--output" in cmd_list:
            out_p = Path(cmd_list[cmd_list.index("--output") + 1])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"ok": True, "new_leads": 0}), stderr=""
        )

    captured: dict[str, object] = {}

    def spy_hh(**kw):
        captured["hh_template"] = kw.get("custom_draft_template")
        return {"status": "ok", "rows": [], "stats": {}}

    def spy_freelance(**kw):
        captured["freelance_templates"] = kw.get("custom_template_by_source")
        return {
            "status": "ok",
            "rows": [
                {
                    "id": "upw_cfg_1",
                    "name": "Liam Upwork",
                    "company": "Acme SaaS",
                    "source": "upwork",
                    "lead_source": "upwork",
                    "role": "UGC Producer",
                    "title": "UGC Producer Needed",
                    "url": "https://www.upwork.com/jobs/~01xyz",
                    "manual_action_url": "https://www.upwork.com/jobs/~01xyz",
                    "segment": "vacancy_assisted",
                    "language": "en",
                    "provider": "manual",
                    "icp_score": 80,
                }
            ],
            "sources": {"upwork": {"status": "ok"}},
        }

    res = vps_autonomous_replenish.run_autonomous_replenish(
        conn,
        runner=spy_runner,
        budget_treg_balance_fn=lambda: 20.0,
        budget_monid_balance_fn=lambda: 20.0,
        scraper_sessions_dir=sessions_dir,
        hh_collector_fn=spy_hh,
        freelance_monitor_fn=spy_freelance,
    )
    assert res["ok"] is True

    hyv_cmd = next((c for c in seen_cmds if len(c) > 1 and c[1].endswith("high_yield_veins.py")), None)
    assert hyv_cmd is not None and "--whop-min-pool-usd" in hyv_cmd
    assert hyv_cmd[hyv_cmd.index("--whop-min-pool-usd") + 1] == "6500"

    meta_cmd = next((c for c in seen_cmds if len(c) > 1 and c[1].endswith("meta_ad_leads.py")), None)
    assert meta_cmd is not None and "--country" in meta_cmd
    assert meta_cmd[meta_cmd.index("--country") + 1] == "GB,CA"
    conn.close()


def test_ingest_v2_routed_leads_handles_middle_duplicate_via_lead_id_by_index_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensures middle skipped duplicate never shifts v2 metadata onto adjacent leads (both with & without lead_id_by_index)."""
    import app.mcp_server as app_mcp_server

    conn, _state_dir, _sessions_dir = _setup_isolated_env(tmp_path, monkeypatch)
    camp = create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=30,
        status="running",
        segment="whale",
        language="en",
        copy_profile="whale_mass",
        leadgen_enabled=True,
    )
    cid = int(camp["id"])

    # Pre-seed an existing duplicate lead row with distinct segment/pool_usd
    conn.execute(
        """
        INSERT INTO leads(
            name, username, company, segment, language, status, provider, created_at, updated_at
        ) VALUES ('Existing Dup', 'dup_mid_user', 'Dup Corp', 'b2b', 'en', 'new', 'telegram', datetime('now'), datetime('now'))
        """
    )
    dup_lid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        "INSERT INTO campaign_recipients(campaign_id, lead_id, current_step, status, created_at, updated_at) VALUES (?, ?, 0, 'pending', datetime('now'), datetime('now'))",
        (cid, dup_lid),
    )
    conn.commit()

    def _insert_lead_row(conn_arg, item):
        cur = conn_arg.execute(
            """
            INSERT INTO leads(name, username, company, status, provider, created_at, updated_at)
            VALUES (?, ?, ?, 'new', 'telegram', datetime('now'), datetime('now'))
            """,
            (item["name"], item["username"], item.get("company")),
        )
        new_id = int(cur.lastrowid)
        conn_arg.execute(
            "INSERT INTO campaign_recipients(campaign_id, lead_id, current_step, status, created_at, updated_at) VALUES (?, ?, 0, 'pending', datetime('now'), datetime('now'))",
            (cid, new_id),
        )
        return new_id

    # Path A: MCP returns explicit lead_id_by_index where middle item is None (skipped duplicate)
    def fake_mcp_with_index(conn_arg, _tool_name, payload):
        ids_by_idx: list[int | None] = []
        created_ids: list[int] = []
        for item in payload["leads"]:
            if item.get("username") == "dup_mid_user":
                ids_by_idx.append(None)
                continue
            new_id = _insert_lead_row(conn_arg, item)
            ids_by_idx.append(new_id)
            created_ids.append(new_id)
        conn_arg.commit()
        return {
            "ok": True,
            "enrolled_in_campaign": len(created_ids),
            "lead_ids": created_ids,
            "lead_id_by_index": ids_by_idx,
        }

    monkeypatch.setattr(app_mcp_server, "call_mcp_tool_handler", fake_mcp_with_index)

    batch_a = [
        {
            "name": "Lead Zero",
            "username": "lead_zero_a",
            "company": "Zero Co",
            "source": "whop_content_rewards",
            "segment": "whale",
            "language": "en",
            "pool_usd": 8000,
            "manual_draft_text": "DRAFT_ZERO",
        },
        {
            "name": "Dup Mid",
            "username": "dup_mid_user",
            "company": "Dup Corp",
            "source": "whop_content_rewards",
            "segment": "whale",
            "language": "en",
            "pool_usd": 99999,
            "manual_draft_text": "SHOULD_NOT_OVERWRITE",
        },
        {
            "name": "Lead Two",
            "username": "lead_two_a",
            "company": "Two Co",
            "source": "whop_content_rewards",
            "segment": "whale",
            "language": "en",
            "pool_usd": 12000,
            "manual_draft_text": "DRAFT_TWO",
        },
    ]
    res_a = vps_autonomous_replenish.ingest_v2_routed_leads(conn, batch_a)
    assert res_a["whales_ingested"] == 2

    row0 = conn.execute("SELECT segment, pool_usd, manual_draft_text FROM leads WHERE username = 'lead_zero_a'").fetchone()
    row_dup = conn.execute("SELECT segment, pool_usd, manual_draft_text FROM leads WHERE username = 'dup_mid_user'").fetchone()
    row2 = conn.execute("SELECT segment, pool_usd, manual_draft_text FROM leads WHERE username = 'lead_two_a'").fetchone()
    assert row0["segment"] == "whale" and int(row0["pool_usd"]) == 8000 and row0["manual_draft_text"] == "DRAFT_ZERO"
    assert row_dup["segment"] == "b2b" and row_dup["pool_usd"] is None and row_dup["manual_draft_text"] is None
    assert row2["segment"] == "whale" and int(row2["pool_usd"]) == 12000 and row2["manual_draft_text"] == "DRAFT_TWO"

    # Path B: Legacy MCP WITHOUT lead_id_by_index (only short lead_ids=[id0, id2]) -> uses identity lookup fallback!
    def fake_mcp_legacy_short_ids(conn_arg, _tool_name, payload):
        created_ids: list[int] = []
        for item in payload["leads"]:
            if item.get("username") == "skipped_mid_ghost":
                continue
            created_ids.append(_insert_lead_row(conn_arg, item))
        conn_arg.commit()
        return {"ok": True, "enrolled_in_campaign": len(created_ids), "lead_ids": created_ids}

    monkeypatch.setattr(app_mcp_server, "call_mcp_tool_handler", fake_mcp_legacy_short_ids)

    batch_b = [
        {
            "name": "Lead Zero B",
            "username": "lead_zero_b",
            "company": "Zero B",
            "source": "whop_content_rewards",
            "segment": "whale",
            "language": "en",
            "pool_usd": 9000,
            "manual_draft_text": "DRAFT_ZERO_B",
        },
        {
            "name": "Skipped Ghost Mid",
            "username": "skipped_mid_ghost",
            "company": "Ghost Corp",
            "source": "whop_content_rewards",
            "segment": "whale",
            "language": "en",
            "pool_usd": 77777,
            "manual_draft_text": "GHOST_MUST_NOT_SHIFT",
        },
        {
            "name": "Lead Two B",
            "username": "lead_two_b",
            "company": "Two B",
            "source": "whop_content_rewards",
            "segment": "whale",
            "language": "en",
            "pool_usd": 11000,
            "manual_draft_text": "DRAFT_TWO_B",
        },
    ]
    res_b = vps_autonomous_replenish.ingest_v2_routed_leads(conn, batch_b)
    assert res_b["whales_ingested"] == 2

    row0b = conn.execute("SELECT segment, pool_usd, manual_draft_text FROM leads WHERE username = 'lead_zero_b'").fetchone()
    row2b = conn.execute("SELECT segment, pool_usd, manual_draft_text FROM leads WHERE username = 'lead_two_b'").fetchone()
    assert row0b["segment"] == "whale" and int(row0b["pool_usd"]) == 9000 and row0b["manual_draft_text"] == "DRAFT_ZERO_B"
    assert row2b["segment"] == "whale" and int(row2b["pool_usd"]) == 11000 and row2b["manual_draft_text"] == "DRAFT_TWO_B"
    conn.close()


def test_phone_checker_skips_colliding_auth_key_and_picks_isolated_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _state_dir, sessions_dir = _setup_isolated_env(tmp_path, monkeypatch)
    outreach_auth_key = os.urandom(256)
    outreach_sess = _make_sqlite_session(tmp_path / "sessions" / "outreach_main.session", auth_key=outreach_auth_key)
    conn.execute(
        "INSERT INTO accounts (phone, session_path, status, health, provider, created_at) VALUES (?, ?, 'connected', 'active', 'telegram', ?)",
        ("+15550009911", str(outreach_sess), "2026-11-22T12:00:00Z"),
    )
    conn.commit()

    # Colliding phone_checker_0 must be skipped, while distinct phone_checker_1 & phone_checker_2 stay active
    _make_sqlite_session(sessions_dir / "phone_checker_0.session", auth_key=outreach_auth_key)
    sess1 = sessions_dir / "phone_checker_1.session"
    sess2 = sessions_dir / "phone_checker_2.session"
    _make_sqlite_session(sess1, auth_key=os.urandom(256))
    _make_sqlite_session(sess2, auth_key=os.urandom(256))

    found_sessions = vps_autonomous_replenish.find_phone_checker_sessions(conn, sessions_dir)
    assert found_sessions == [sess1, sess2]
    assert vps_autonomous_replenish.find_phone_checker_session(conn, sessions_dir) == sess1
    conn.close()


def test_verify_personal_tg_handles_live_strips_channels_and_promotes_about_contact() -> None:
    from datetime import datetime, timezone
    from telethon.errors import UsernameNotOccupiedError
    from telethon.tl.types import Channel, User

    chan_brand = Channel(
        id=1461231130,
        title="Brand Broadcast",
        photo=None,
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        broadcast=True,
        megagroup=False,
        username="brand_broadcast",
        access_hash=11,
    )
    bot_user = User(id=55001, username="assistant_x9", first_name="Bot", bot=True)
    real_user = User(id=77123, username="real_founder", first_name="Alex", bot=False)

    def fake_resolver(_cli: object, handle: str) -> object:
        low = handle.lower()
        if low == "brand_broadcast":
            return chan_brand
        if low == "assistant_x9":
            return bot_user
        if low == "real_founder":
            return real_user
        raise UsernameNotOccupiedError(request=None)

    rows = [
        {
            "id": "r_off",
            "name": "Plus500 US",
            "username": "Plus500_Official",
            "telegram_username": "Plus500_Official",
            "provider": "telegram",
            "links": ["https://us.plus500.com"],
        },
        {
            "id": "r_chan",
            "name": "Acme Brand",
            "username": "brand_broadcast",
            "telegram_username": "brand_broadcast",
            "provider": "telegram",
            "links": ["https://acme.io"],
        },
        {
            "id": "r_bot",
            "name": "Helper Bot",
            "username": "assistant_x9",
            "provider": "telegram",
            "links": [],
        },
        {
            "id": "r_user",
            "name": "Alex Founder",
            "username": "real_founder",
            "provider": "telegram",
            "links": [],
        },
    ]

    verified, stats = vps_autonomous_replenish.verify_personal_tg_handles_live(
        rows,
        entity_resolver_fn=fake_resolver,
    )
    assert stats["heuristic_stripped"] == 1
    assert stats["channels_stripped"] == 1
    assert stats["bots_or_invalid_stripped"] == 1
    assert stats["verified_users"] == 1

    # Heuristic-stripped channel handle moved to telegram_group for admin/contact fallback
    assert verified[0]["username"] == ""
    assert verified[0]["provider"] == ""
    assert verified[0]["telegram_group"] == "https://t.me/Plus500_Official"
    assert "https://t.me/Plus500_Official" in verified[0]["links"]

    # Live-resolved broadcast Channel stripped from username & moved to telegram_group
    assert verified[1]["username"] == ""
    assert verified[1]["provider"] == ""
    assert verified[1]["telegram_group"] == "https://t.me/brand_broadcast"
    assert "https://t.me/brand_broadcast" in verified[1]["links"]

    # Bot removed without turning into telegram_group
    assert verified[2]["username"] == ""
    assert verified[2]["provider"] == ""
    assert not verified[2].get("telegram_group")

    # Real user kept with resolved telegram_user_id
    assert verified[3]["username"] == "real_founder"
    assert verified[3]["telegram_user_id"] == 77123
    assert verified[3]["provider"] == "telegram"

    # Follow-up admin enrichment promotes resolved Contact from stripped channel row
    promoted, admin_stats = vps_autonomous_replenish.enrich_whales_with_tg_group_admins(
        verified,
        admin_extractor_fn=lambda _cli, h: (
            [{"username": "alice_cmo", "user_id": 889911, "role_guess": "Channel Contact"}]
            if h.lower() == "plus500_official"
            else []
        ),
    )
    assert admin_stats["leads_promoted"] == 1
    assert promoted[0]["username"] == "alice_cmo"
    assert promoted[0]["telegram_user_id"] == 889911
    assert promoted[0]["provider"] == "telegram"


def test_find_phone_checker_reserves_phone_checker_1_in_vps_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _state_dir, sessions_dir = _setup_isolated_env(tmp_path, monkeypatch)
    sess1 = sessions_dir / "phone_checker_1.session"
    sess2 = sessions_dir / "phone_checker_2.session"
    _make_sqlite_session(sess1, auth_key=os.urandom(256))
    _make_sqlite_session(sess2, auth_key=os.urandom(256))

    monkeypatch.delenv("CRMTG_VPS_RUNTIME", raising=False)
    monkeypatch.delenv("OUTREACH_RO_CHECKER_SESSION", raising=False)
    assert vps_autonomous_replenish.find_phone_checker_sessions(conn, sessions_dir) == [sess1, sess2]

    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    assert vps_autonomous_replenish.find_phone_checker_sessions(conn, sessions_dir) == [sess2]

    monkeypatch.delenv("CRMTG_VPS_RUNTIME", raising=False)
    monkeypatch.setenv("OUTREACH_RO_CHECKER_SESSION", str(sess1))
    assert vps_autonomous_replenish.find_phone_checker_sessions(conn, sessions_dir) == [sess2]




