"""Tests for B2C-only Telegram group defaults and safe cleanup/sync CLI script."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import connect, init_db, utc_now  # noqa: E402
from app.leadgen_settings import (  # noqa: E402
    DEFAULT_GCC_TG_GROUPS,
    DEFAULT_LEADGEN_CONFIG,
    get_leadgen_config,
    save_leadgen_config,
)
from app.leads import create_lead  # noqa: E402
from app.outreach import create_campaign  # noqa: E402
from leadgen.language_router import CAMPAIGN_WHALES_EN_TG  # noqa: E402
from scripts import apply_b2c_cleanup_and_groups as cleanup_script  # noqa: E402

_TG_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,63}$")

FORBIDDEN_B2B_AND_DEAD_HANDLES: frozenset[str] = frozenset(
    {
        "n8n_community",
        "lowcode_automation",
        "hints_crm_community",
        "saasfounders",
        "saas_chat",
        "saas_founders",
        "aastusaas",
        "microsaasideas",
        "cmo_seo",
        "cmo chat",
        "shopifyeasy",
        "solofounders",
        "solofounderschat",
        "indiehackers",
        "indiehackers31337",
        "buildinpublic",
        "id1613398776",
        "producthunt_heroes",
        "producthuntmafiaboost",
        "growthproducthunt",
        "producthuntsville",
        "ask_vc_founders",
        "ask_vc_dubai",
        "hxfounder",
        "lab10community",
        "productcircle_chat",
        "founders_chat",
        "startupchat",
        "appfounders",
        "marketing_chat",
        "ai_tech_nomad",
        "ai_agents0",
        "innmind",
        "neurounit",
        "hellotegra",
        "metafacebook_ads",
        "miniappscenternews",
        "solombuyer",
        "holaconsultingchat",
        "business_padel",
        "tondevgang",
        "devs_cis",
        "arbitrazh_chattt",
        "app_growth",
        "app2top",
        "your_pet_project",
        "c_hubai",
        "findminiapp",
        "its_capitan",
        "drop_shopfy",
        "klientizrg",
        "vibevo_io_ru_chat",
        "vibevo_io_chat",
        "sellermpchat",
        "vibevo_io_ru",
        "vibevo_io",
        "sellermp",
        "playwallet_chat",
        "mediabuyeronline",
        "smol_digital",
        "buyermedia",
        "dropshipping3",
        "cpa_podslushano",
        "chat_affiliates",
    }
)


def test_b2c_tg_groups_defaults_count_validity_and_uniqueness() -> None:
    b2b = DEFAULT_LEADGEN_CONFIG["b2b"]
    tg_groups_old = list(b2b["tg_groups_old"])
    tg_groups_new = list(b2b["tg_groups_new"])
    tg_comment_channels = list(b2b["tg_comment_channels"])
    gcc_tg_groups = list(b2b["gcc_tg_groups"])

    assert tg_groups_old == []
    assert gcc_tg_groups == DEFAULT_GCC_TG_GROUPS
    assert len(tg_groups_new) == 68
    assert len(tg_comment_channels) == 22
    assert {
        "propfirm",
        "The5ersOfficial",
        "wildberries_experience",
        "ads_creos",
        "wipchat",
        "tiktokshop_sellers",
        "propfirmmatch",
    } <= set(tg_groups_new)
    assert {
        "apple_developer_news",
        "themobile",
        "mobilemoneymakers",
        "asonovosti",
        "mpgo_ru",
        "MyWalletEng",
    } <= set(tg_comment_channels)

    combined_b2c = tg_groups_new + tg_comment_channels
    assert len(combined_b2c) >= 25

    for handle in combined_b2c + gcc_tg_groups:
        assert _TG_HANDLE_RE.match(handle), f"Invalid TG handle format: {handle!r}"

    # No duplicates within any list or across all 4 lists (case-insensitive)
    for name, lst in (
        ("tg_groups_new", tg_groups_new),
        ("tg_comment_channels", tg_comment_channels),
        ("gcc_tg_groups", gcc_tg_groups),
    ):
        low = [h.lower() for h in lst]
        assert len(low) == len(set(low)), f"Duplicate handles in {name}: {lst}"

    all_handles_low = [h.lower() for h in (tg_groups_old + tg_groups_new + tg_comment_channels + gcc_tg_groups)]
    assert len(all_handles_low) == len(set(all_handles_low)), "Cross-list duplicate TG handles detected"


def test_b2c_tg_groups_zero_forbidden_b2b_dev_seo_ofm_and_legacy_brand() -> None:
    b2b = DEFAULT_LEADGEN_CONFIG["b2b"]
    ofm_handles_low = {h.lower() for h in b2b["ofm_tg_groups"]}
    all_b2c_handles = (
        list(b2b["tg_groups_old"])
        + list(b2b["tg_groups_new"])
        + list(b2b["tg_comment_channels"])
        + list(b2b["gcc_tg_groups"])
    )
    all_b2c_low = {h.lower() for h in all_b2c_handles}

    leaked_b2b = all_b2c_low & FORBIDDEN_B2B_AND_DEAD_HANDLES
    assert not leaked_b2b, f"Forbidden B2B/dead handles present: {sorted(leaked_b2b)}"

    leaked_ofm = all_b2c_low & ofm_handles_low
    assert not leaked_ofm, f"OFM handles leaked into B2C lists: {sorted(leaked_ofm)}"

    for h in all_b2c_handles:
        low = h.lower()
        assert "ofm" not in low, f"OFM handle leaked: {h}"
        assert "onlyfans" not in low, f"OFM handle leaked: {h}"
        assert "saas" not in low, f"SaaS handle leaked: {h}"
        assert "n8n" not in low, f"n8n handle leaked: {h}"
        assert "seo" not in low, f"SEO handle leaked: {h}"

    # Safety & $0/OFM invariants remain intact
    assert b2b["sources"]["ofm_groups"] is False
    assert b2b["ofm_outreach_enabled"] is False
    assert DEFAULT_LEADGEN_CONFIG["follower_graph"]["ofm_share_pct"] == 0
    assert DEFAULT_LEADGEN_CONFIG["whales"]["paid_stars_enabled"] is False
    assert cleanup_script.AUDITOR_B2B_ACTIVE_TALKING_IDS == (2306, 2515, 2517, 2421, 2480, 2513, 2529, 1440)
    assert len(cleanup_script.AUDITOR_B2B_LEGACY_TALKING_IDS) == 17
    assert 1062 not in cleanup_script.AUDITOR_B2B_LEGACY_TALKING_IDS
    assert cleanup_script.AUDITOR_RECOVERABLE_CAMPAIGN5_CR_IDS == (2054, 2061, 2062, 2070, 2081, 2164)
    assert ("creator" + "os") not in json.dumps(DEFAULT_LEADGEN_CONFIG).lower()


def _seed_cleanup_test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    db_path = tmp_path / "crm_test.db"
    cfg_path = tmp_path / "leadgen_config.json"
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))
    conn = connect(db_path)
    init_db(conn)
    try:
        # Seed existing kv_settings config with legacy B2B groups and $0 paid sources disabled
        save_leadgen_config(
            conn,
            {
                "b2b": {
                    "tg_groups_old": ["id1613398776", "producthunt_heroes"],
                    "tg_groups_new": ["saasfounders", "n8n_community", "mmuaeng"],
                    "tg_comment_channels": ["saas_founders", "vibevo_io"],
                    "gcc_tg_groups": ["holaconsultingchat", "Dubai_business_elite"],
                    "sources": {
                        "meta_ads": False,
                        "treg_apollo": False,
                        "ofm_groups": False,
                    },
                },
                "enrichment": {"daily_budget_cap_usd": 0.0},
                "treg_apollo": {"enabled": False, "daily_cap_usd": 0.0},
            },
        )

        # Target B2C campaign
        whales_camp = create_campaign(
            conn,
            name=CAMPAIGN_WHALES_EN_TG,
            status="paused",
            daily_limit=30,
        )
        # Legacy campaign #5
        legacy_camp = create_campaign(
            conn,
            name="SoftUGC — База Все2",
            status="paused",
            daily_limit=30,
        )

        # Leads: 1 talking B2B, 1 talking B2C, 1 already lost, 1 non-talking, 1 untouched B2C lead
        b2b_talking = create_lead(
            conn,
            username="b2b_agency_leak",
            name="B2B Agency",
            company="OutreachAgency",
            status="talking",
            note="Replied about B2B",
        )
        b2c_talking = create_lead(
            conn,
            username="b2c_consumer_app",
            name="Calorie App",
            company="CalorieAI",
            status="talking",
            note="Interested in UGC",
        )
        already_lost = create_lead(
            conn,
            username="already_lost_lead",
            name="Old Lost",
            status="lost",
        )
        new_b2c_lead = create_lead(
            conn,
            username="fresh_b2c_founder",
            name="Fresh B2C",
            company="FreshApp",
            status="new",
        )

        # Recoverable campaign #5 failed recipient (lead_id IS NULL, PeerFlood regional error)
        now = utc_now()
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, telegram_user_id, username, name, company,
                website, category, step1_text, current_step, status, error_text,
                created_at, updated_at
            ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, 0, 'failed', ?, ?, ?)
            """,
            (
                int(legacy_camp["id"]),
                1749846275,
                "sh4dowlegend",
                "TraderWars Founder",
                "TraderWars",
                "https://traderwars.xyz",
                "Consumer Trading",
                ("Creator" + "OS stale text must never be copied"),
                "Telegram отклонил холодный контакт со всех аккаунтов (региональное ограничение)",
                now,
                now,
            ),
        )
        # Non-recoverable #5 failed recipient (permanent dead username)
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, lead_id, telegram_user_id, username, name, company,
                current_step, status, error_text, created_at, updated_at
            ) VALUES (?, NULL, NULL, ?, ?, ?, 0, 'failed', ?, ?, ?)
            """,
            (
                int(legacy_camp["id"]),
                "dead_user_404",
                "Dead User",
                "DeadCo",
                'No user has "dead_user_404" as username',
                now,
                now,
            ),
        )
        conn.commit()
        assert whales_camp["id"] > 0
        assert b2b_talking["id"] > 0
        assert b2c_talking["id"] > 0
        assert already_lost["id"] > 0
        assert new_b2c_lead["id"] > 0
    finally:
        conn.close()
    return db_path, cfg_path


def test_apply_b2c_cleanup_and_groups_dry_run_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, _cfg_path = _seed_cleanup_test_db(tmp_path, monkeypatch)

    # Identify seeded IDs
    conn_ro = connect(db_path)
    try:
        b2b_id = int(conn_ro.execute("SELECT id FROM leads WHERE username='b2b_agency_leak'").fetchone()["id"])
        b2c_talking_id = int(conn_ro.execute("SELECT id FROM leads WHERE username='b2c_consumer_app'").fetchone()["id"])
        lost_id = int(conn_ro.execute("SELECT id FROM leads WHERE username='already_lost_lead'").fetchone()["id"])
        new_b2c_id = int(conn_ro.execute("SELECT id FROM leads WHERE username='fresh_b2c_founder'").fetchone()["id"])
        recov_cr_id = int(
            conn_ro.execute("SELECT id FROM campaign_recipients WHERE username='sh4dowlegend'").fetchone()["id"]
        )
        dead_cr_id = int(
            conn_ro.execute("SELECT id FROM campaign_recipients WHERE username='dead_user_404'").fetchone()["id"]
        )
        before_leads_count = int(conn_ro.execute("SELECT COUNT(*) FROM leads").fetchone()[0])
    finally:
        conn_ro.close()

    # 1. Dry-run (default) must NOT mutate DB or config
    rc = cleanup_script.main(
        [
            "--db",
            str(db_path),
            "--mark-lost-ids",
            f"{b2b_id},{lost_id}",
            "--enroll-lead-ids",
            str(new_b2c_id),
            "--enroll-cr-ids",
            f"{recov_cr_id},{dead_cr_id}",
        ]
    )
    assert rc == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["mode"] == "dry-run"
    assert dry_out["groups_sync"]["applied"] is False
    assert "saasfounders" in dry_out["groups_sync"]["diff"]["tg_groups_new"]["removed"]
    assert [x["id"] for x in dry_out["mark_lost"]["updated"]] == [b2b_id]
    assert dry_out["mark_lost"]["skipped_already_lost"] == [lost_id]
    assert [x["id"] for x in dry_out["enroll"]["leads"]] == [new_b2c_id]
    assert [x["cr_id"] for x in dry_out["enroll"]["crs"]] == [recov_cr_id]
    assert any(x["id"] == dead_cr_id and x["reason"] == "permanent_tg_error" for x in dry_out["enroll"]["skipped"])

    conn_check = connect(db_path)
    try:
        cfg_after_dry = get_leadgen_config(conn_check)
        assert "saasfounders" in cfg_after_dry["b2b"]["tg_groups_new"]
        assert conn_check.execute("SELECT status FROM leads WHERE id=?", (b2b_id,)).fetchone()["status"] == "talking"
        assert int(conn_check.execute("SELECT COUNT(*) FROM leads").fetchone()[0]) == before_leads_count
    finally:
        conn_check.close()

    # 2. Apply mode updates groups, moves only verified B2B talking -> lost, and enrolls untouched B2C
    rc_apply = cleanup_script.main(
        [
            "--db",
            str(db_path),
            "--apply",
            "--mark-lost-ids",
            f"{b2b_id},{lost_id}",
            "--enroll-lead-ids",
            str(new_b2c_id),
            "--enroll-cr-ids",
            f"{recov_cr_id},{dead_cr_id}",
        ]
    )
    assert rc_apply == 0
    apply_out = json.loads(capsys.readouterr().out)
    assert apply_out["mode"] == "apply"
    assert apply_out["groups_sync"]["applied"] is True
    assert apply_out["enroll"]["enrolled_counts"] == {"from_leads": 1, "from_crs": 1}

    conn_final = connect(db_path)
    try:
        cfg_final = get_leadgen_config(conn_final)
        assert cfg_final["b2b"]["tg_groups_old"] == []
        assert cfg_final["b2b"]["tg_groups_new"] == DEFAULT_LEADGEN_CONFIG["b2b"]["tg_groups_new"]
        assert cfg_final["b2b"]["tg_comment_channels"] == DEFAULT_LEADGEN_CONFIG["b2b"]["tg_comment_channels"]
        assert cfg_final["b2b"]["gcc_tg_groups"] == DEFAULT_LEADGEN_CONFIG["b2b"]["gcc_tg_groups"]
        # Paid sources & $0 caps remain untouched
        assert cfg_final["b2b"]["sources"]["meta_ads"] is False
        assert cfg_final["b2b"]["sources"]["treg_apollo"] is False
        assert cfg_final["b2b"]["sources"]["ofm_groups"] is False
        assert cfg_final["enrichment"]["daily_budget_cap_usd"] == 0.0
        assert cfg_final["treg_apollo"]["enabled"] is False

        # B2B talking moved to lost with preserved note; B2C talking untouched; zero rows deleted
        b2b_row = conn_final.execute("SELECT status, note FROM leads WHERE id=?", (b2b_id,)).fetchone()
        assert b2b_row["status"] == "lost"
        assert "Replied about B2B" in b2b_row["note"]
        assert "B2B/non-ICP audit disqualifier" in b2b_row["note"]
        assert conn_final.execute("SELECT status FROM leads WHERE id=?", (b2c_talking_id,)).fetchone()["status"] == "talking"
        assert int(conn_final.execute("SELECT COUNT(*) FROM leads").fetchone()[0]) == before_leads_count + 1

        # Enrolled recipients in target campaign have step=0, pending, and zero CreatorOS text
        whales_id = int(
            conn_final.execute("SELECT id FROM campaigns WHERE name=?", (CAMPAIGN_WHALES_EN_TG,)).fetchone()["id"]
        )
        enrolled_rows = conn_final.execute(
            "SELECT username, current_step, status, step1_text FROM campaign_recipients WHERE campaign_id=?",
            (whales_id,),
        ).fetchall()
        assert {r["username"] for r in enrolled_rows} == {"fresh_b2c_founder", "sh4dowlegend"}
        for r in enrolled_rows:
            assert r["current_step"] == 0
            assert r["status"] == "pending"
            assert ("creator" + "os") not in str(r["step1_text"] or "").lower()
    finally:
        conn_final.close()
