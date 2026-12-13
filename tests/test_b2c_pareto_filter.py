from __future__ import annotations

import json
import subprocess
from pathlib import Path

from app.db import connect, init_db
from leadgen.budget_guard import get_daily_enrichment_spend
from leadgen import sync_manual_outreach_sheet, treg_client
from leadgen.supply_side import (
    b2b_or_ofm_reject_reason,
    sniper_reject_reason,
    whale_icp_reject_reason,
)
from leadgen.vps_autonomous_replenish import split_tg_and_direct_x_leads


def test_strict_b2c_filter_rejects_ofm_and_b2b_allows_b2c() -> None:
    ofm_row = {
        "company": "Velvet OnlyFans Agency",
        "category": "OFM",
        "what_they_do": "OnlyFans & Fanvue model management with chatters",
    }
    b2b_saas = {
        "company": "PipeOps Cloud",
        "category": "B2B SaaS",
        "what_they_do": "Enterprise DevOps CI/CD observability platform for B2B sales teams",
    }
    agency_row = {
        "company": "Peak Outbound Studio",
        "category": "Consumer",
        "what_they_do": "B2B marketing agency helping SaaS teams book demos",
    }
    b2c_ai = {
        "company": "GlowCam AI",
        "category": "Consumer AI App",
        "what_they_do": "iOS consumer AI video avatar & reels editor for creators",
    }
    b2c_d2c = {
        "company": "LumaSkin",
        "category": "E-com / D2C",
        "what_they_do": "D2C skincare & beauty routine brand sold on Shopify",
    }
    b2c_tma = {
        "company": "TonQuest",
        "category": "Telegram Mini App",
        "what_they_do": "Consumer Web3 Mini App game on TON with 120k players",
    }

    assert b2b_or_ofm_reject_reason(ofm_row)
    assert sniper_reject_reason(ofm_row)
    assert whale_icp_reject_reason(ofm_row)

    assert b2b_or_ofm_reject_reason(b2b_saas)
    assert sniper_reject_reason(b2b_saas)
    assert whale_icp_reject_reason(b2b_saas)

    assert b2b_or_ofm_reject_reason(agency_row)
    assert sniper_reject_reason(agency_row)

    assert b2b_or_ofm_reject_reason(b2c_ai) == ""
    assert sniper_reject_reason(b2c_ai) == ""
    assert whale_icp_reject_reason(b2c_ai) == ""

    assert b2b_or_ofm_reject_reason(b2c_d2c) == ""
    assert b2b_or_ofm_reject_reason(b2c_tma) == ""


def test_split_tg_and_google_sheets_routes_strictly_b2c(tmp_path: Path) -> None:
    final_jsonl = tmp_path / "wave.final.jsonl"
    direct_x_jsonl = tmp_path / "direct_x_leads.jsonl"

    rows = [
        # 1. Valid B2C TG lead -> stays in final_jsonl
        {
            "username": "@founder_b2c",
            "name": "Sam",
            "company": "FitSnap App",
            "category": "Consumer AI App",
            "what_they_do": "Mobile calorie tracker app on iOS",
            "project_url": "https://fitsnap.app",
            "icp_score": 90,
        },
        # 2. Valid B2C WA-only lead -> goes to direct_x_leads.jsonl (Google Sheets), NOT TG CRM
        {
            "name": "Maya",
            "company": "PureGlow D2C",
            "category": "D2C Skincare",
            "what_they_do": "D2C consumer serum brand",
            "project_url": "https://pureglow.shop",
            "whatsapp": "https://wa.me/447700900123",
            "phone": "+447700900123",
            "provider": "whatsapp",
            "icp_score": 88,
        },
        # 3. Valid B2C X/Email lead -> goes to direct_x_leads.jsonl (Google Sheets)
        {
            "name": "Leo",
            "company": "TonaPet App",
            "category": "Consumer App",
            "what_they_do": "Consumer mobile pet training app",
            "project_url": "https://tonapet.com",
            "founder_x": "https://x.com/leotonapet",
            "work_email": "leo@tonapet.com",
            "icp_score": 86,
        },
        # 4. B2B SaaS with TG handle -> dropped
        {
            "username": "@b2b_ceo",
            "name": "Dan",
            "company": "Acme ERP",
            "category": "B2B SaaS",
            "what_they_do": "Enterprise ERP & DevOps compliance SaaS",
            "project_url": "https://acme-erp.io",
            "icp_score": 95,
        },
        # 5. OFM with TG handle -> dropped
        {
            "username": "@ofm_boss",
            "name": "Kate",
            "company": "Paris OFM",
            "segment": "ofm",
            "what_they_do": "OnlyFans management agency",
            "project_url": "https://parisofm.co",
            "icp_score": 95,
        },
    ]
    final_jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    stats = split_tg_and_direct_x_leads(final_jsonl, direct_x_jsonl)
    assert stats["tg_wa_kept"] == 1
    assert stats["direct_x_added"] == 2
    assert stats["dropped"] == 2

    kept_tg = [json.loads(line) for line in final_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(kept_tg) == 1
    assert kept_tg[0]["username"] == "founder_b2c"
    assert kept_tg[0]["provider"] == "telegram"

    routed_sheets = [json.loads(line) for line in direct_x_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    companies = {r["company"] for r in routed_sheets}
    assert companies == {"PureGlow D2C", "TonaPet App"}


def test_sync_manual_sheet_collect_tab_candidates_enforces_b2c_only() -> None:
    db_rows = [
        {
            "id": 1,
            "name": "Elena",
            "company": "SkinBloom",
            "niche": "D2C Skincare",
            "description": "D2C consumer skincare brand",
            "url": "https://skinbloom.com",
            "email": "elena@skinbloom.com",
        },
        {
            "id": 2,
            "name": "Bob",
            "company": "CloudDevOps",
            "niche": "B2B SaaS",
            "description": "Developer tools & Kubernetes CI/CD for enterprise",
            "url": "https://clouddevops.io",
            "email": "bob@clouddevops.io",
        },
        {
            "id": 3,
            "name": "Pierre",
            "company": "FranceOFM",
            "niche": "OFM",
            "description": "OnlyFans creator management",
            "url": "https://franceofm.fr",
            "email": "pierre@franceofm.fr",
        },
    ]
    by_tab, stats = sync_manual_outreach_sheet.collect_tab_candidates(
        db_rows,
        [],
        existing_keys_by_tab={t: set() for t in sync_manual_outreach_sheet.ALL_SYNC_TABS},
    )
    assert len(by_tab[sync_manual_outreach_sheet.TAB_EMAIL]) == 1
    assert stats["rejected_icp"] >= 2


def test_treg_client_call_logs_spend_to_enrichment_ledger(tmp_path: Path, monkeypatch) -> None:
    db_file = tmp_path / "crm_test.db"
    conn = connect(db_file)
    init_db(conn)
    conn.close()

    monkeypatch.setenv("CRMTG_DB_PATH", str(db_file))
    monkeypatch.setenv("TREG_ENRICH", "1")
    monkeypatch.setattr(treg_client, "treg_bin", lambda: "/usr/bin/treg")

    def _fake_run(cmd, **_kwargs):
        payload = {
            "_treg": {"http_status": 200, "charged_micro": 25000},
            "result": {"ok": True, "screen_name": "testuser"},
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(treg_client.subprocess, "run", _fake_run)

    res = treg_client.call("/twitter/user", query={"screen_name": "testuser"})
    assert res == {"ok": True, "screen_name": "testuser"}

    status, status_body = treg_client.call_status("/twitter/search", query={"q": "ai app"})
    assert status == 200
    assert status_body == {"ok": True, "screen_name": "testuser"}

    check_conn = connect(db_file)
    try:
        spent = get_daily_enrichment_spend(check_conn, provider="treg")
        rows = check_conn.execute(
            "SELECT provider, endpoint, cost_usd, hit FROM enrichment_ledger ORDER BY id ASC"
        ).fetchall()
        assert len(rows) == 2
        assert abs(spent - 0.05) < 1e-6
    finally:
        check_conn.close()

    monkeypatch.setenv("TREG_ENRICH", "0")
    assert treg_client.call("/twitter/user") is None
