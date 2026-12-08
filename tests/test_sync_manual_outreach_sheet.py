from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.db import connect, init_db, utc_now
from leadgen import sync_manual_outreach_sheet as smos


def _seed_test_db(db_path: Path) -> None:
    conn = connect(db_path)
    init_db(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    if "do_not_contact" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN do_not_contact INTEGER NOT NULL DEFAULT 0")
    now = utc_now()
    rows = [
        # 1. Valid multi-channel DTC brand (Non-US WA + X + IG + Founder email + LinkedIn)
        (
            "GlowSkin UAE",
            "Sara Al Maktoum",
            "https://glowskin.ae",
            "glowskin.ae",
            "+971501234567",
            "sara@glowskin.ae",
            "D2C Skincare brand in Dubai scaling Meta video ads",
            "Beauty & Skincare",
            "meta_ads",
            "b2b",
            "new",
            "https://instagram.com/glowskin_fresh",
            json.dumps(
                {
                    "founder_x": "https://x.com/glowskin_fresh",
                    "founder_linkedin": "https://www.linkedin.com/in/sara-almaktoum",
                    "role": "Founder",
                }
            ),
            0,
        ),
        # 2. Valid US +1 WA + valid growth email + X stale (filtered by freshness)
        (
            "TrackCal AI",
            "Alex Rivera",
            "https://trackcal.app",
            "trackcal.app",
            "+14155551234",
            "growth@trackcal.app",
            "Mobile calorie tracker app with iOS subscription",
            "Consumer App",
            "app_stores",
            "whale",
            "new",
            "https://x.com/trackcal_stale",
            json.dumps({"role": "Head of Growth"}),
            0,
        ),
        # 3. Email-only lead with trap info@ + archived X -> Email ignored, X blocked by archive
        (
            "TrapCo",
            "Bob",
            "https://trapco.io",
            "trapco.io",
            "",
            "info@trapco.io",
            "App subscription",
            "App",
            "yc_ph",
            "b2b",
            "new",
            "https://x.com/arch_stale_x",
            "{}",
            0,
        ),
        # 4. Already existing on X tab -> skipped by tab dedup
        (
            "ExistingBrand",
            "Jane",
            "https://existing.com",
            "existing.com",
            "",
            "noreply@existing.com",
            "D2C fitness brand",
            "Fitness",
            "meta_ads",
            "b2b",
            "new",
            "https://x.com/existing_handle",
            "{}",
            0,
        ),
        # 5. DNC lead -> skipped completely
        (
            "DoNotTouch",
            "Dan",
            "https://dnt.io",
            "dnt.io",
            "+14159998888",
            "dan@dnt.io",
            "App",
            "App",
            "meta_ads",
            "b2b",
            "new",
            "https://x.com/dnt_handle",
            "{}",
            1,
        ),
        # 6. Supply side agency -> rejected
        (
            "Pixel UGC Agency",
            "Agency Owner",
            "https://pixelugc.co",
            "pixelugc.co",
            "+447700900111",
            "ceo@pixelugc.co",
            "Full service UGC agency helping brands scale",
            "Marketing Agency",
            "external",
            "b2b",
            "new",
            "https://x.com/pixelugc_agency",
            "{}",
            0,
        ),
    ]
    for r in rows:
        conn.execute(
            """
            INSERT INTO leads (
                company, name, url, company_domain, phone, email,
                description, niche, lead_source, segment, status,
                manual_action_url, secondary_contact_json, do_not_contact,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*r, now, now),
        )
    conn.commit()
    conn.close()


def test_sync_manual_outreach_sheet_append_only_dedup_freshness_and_email_tab(tmp_path: Path) -> None:
    db_path = tmp_path / "crm_sync.db"
    _seed_test_db(db_path)

    direct_x_path = tmp_path / "direct_x.jsonl"
    direct_x_path.write_text(
        json.dumps(
            {
                "company": "PropFundedX",
                "founder_name": "Liam Chen",
                "role": "CEO",
                "project_url": "https://propfundedx.com",
                "founder_x": "https://x.com/propf_noposts",
                "work_email": "liam@propfundedx.com",
                "description": "Prop trading firm scaling funded trader payouts",
                "lead_source": "treg_apollo",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    tab_values: dict[str, list[list[Any]]] = {
        smos.TAB_WA_NON_US: [list(smos.SYNC_SHEET_HEADERS)],
        smos.TAB_WA_US: [list(smos.SYNC_SHEET_HEADERS)],
        smos.TAB_LINKEDIN: [list(smos.SYNC_SHEET_HEADERS)],
        smos.TAB_X: [
            list(smos.SYNC_SHEET_HEADERS),
            [True, "Написал", "Alex", "2026-12-08", "", "🟢 Tier-1", "Global", "Fitness", "ExistingBrand", "Jane", "https://x.com/existing_handle", "", "https://existing.com", "Fitness", "Hey", "meta_ads"],
        ],
        smos.TAB_IG: [list(smos.SYNC_SHEET_HEADERS)],
        smos.ARCHIVE_TAB_NAME: [
            ["Вкладка", "Причина", "Возраст поста (дн.)"] + list(smos.SYNC_SHEET_HEADERS),
            ["X (Twitter)", "Пост >60д", 400, False, "Не писал", "", "", "", "🟡 Tier-2", "Global", "App", "TrapCo", "Bob", "https://x.com/arch_stale_x", "", "https://trapco.io", "App", "Hey", "yc_ph"],
        ],
        smos.SUMMARY_TAB_NAME: [
            ["SoftUGC — Ручной аутрич"],
            [],
            [],
            ["Вкладка (Канал)", "Всего лидов", "Зачёркнуто (✓)", "Не писал", "Написал", "Жду ответа", "Ответил", "Созвон назначен", "Отказ / Не ЦА", "🟢 Tier-1"],
            [smos.TAB_WA_NON_US, "=COUNTA('WhatsApp (Non-US)'!I2:I)"],
            [smos.TAB_LINKEDIN, "=COUNTA(LinkedIn!I2:I)"],
            [smos.TAB_X, "=COUNTA('X (Twitter)'!I2:I)"],
            [smos.TAB_IG, "=COUNTA(Instagram!I2:I)"],
            [smos.TAB_WA_US, "=COUNTA('WhatsApp (US +1)'!I2:I)"],
            ["ИТОГО по вкладкам", "=SUM(B5:B9)", "=SUM(C5:C9)", "=SUM(D5:D9)", "=SUM(E5:E9)", "=SUM(F5:F9)", "=SUM(G5:G9)", "=SUM(H5:H9)", "=SUM(I5:I9)", "=SUM(J5:J9)"],
        ],
    }
    sheet_ids = {name: idx + 1 for idx, name in enumerate(tab_values.keys())}
    calls: list[tuple[str, str]] = []

    def fake_http(method: str, url: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        import urllib.parse

        calls.append((method, url))
        if ":clear" in url:
            raise AssertionError(f"Append-only sync must NEVER clear existing tabs: {url}")
        if "?fields=sheets.properties" in url:
            return {"sheets": [{"properties": {"sheetId": sid, "title": title}} for title, sid in sheet_ids.items()]}
        if method == "GET" and "/values/" in url:
            a1 = urllib.parse.unquote(url.split("/values/", 1)[1].split("?", 1)[0])
            tab = a1.split("!", 1)[0].strip("'")
            return {"values": tab_values.get(tab, [])}
        if method == "POST" and ":batchUpdate" in url and body:
            for req in body.get("requests") or []:
                if "addSheet" in req:
                    title = req["addSheet"]["properties"]["title"]
                    sheet_ids[title] = max(sheet_ids.values()) + 1
                    tab_values[title] = []
                elif "insertDimension" in req:
                    rng = req["insertDimension"]["range"]
                    for t_name, sid in sheet_ids.items():
                        if sid == rng["sheetId"]:
                            tab_values[t_name].insert(rng["startIndex"], [])
            return {}
        if method == "PUT" and "/values/" in url and body:
            a1 = urllib.parse.unquote(url.split("/values/", 1)[1].split("?", 1)[0])
            tab = a1.split("!", 1)[0].strip("'")
            rows_in = body.get("values") or []
            if tab == smos.TAB_EMAIL:
                tab_values[tab] = list(rows_in)
            elif tab == smos.SUMMARY_TAB_NAME:
                # Apply row update into Сводка at start row
                cell_part = a1.split("!", 1)[1].split(":", 1)[0]
                start_row = int("".join(ch for ch in cell_part if ch.isdigit()))
                while len(tab_values[tab]) < start_row + len(rows_in) - 1:
                    tab_values[tab].append([])
                for i, r in enumerate(rows_in):
                    tab_values[tab][start_row - 1 + i] = list(r)
            else:
                raise AssertionError(f"Unexpected PUT on existing tab {tab}: {url}")
            return {}
        if method == "POST" and ":append" in url and body:
            a1 = urllib.parse.unquote(url.split("/values/", 1)[1].split(":append", 1)[0])
            tab = a1.split("!", 1)[0].strip("'")
            tab_values[tab].extend(body.get("values") or [])
            return {}
        return {}

    def fake_freshness(platform: str, target: str, *, max_age_days: int = 60, **kwargs: Any) -> dict[str, Any]:
        if "stale" in target:
            return {"status": "stale_post", "fresh": False, "last_post_age_days": 140.0}
        if "noposts" in target:
            return {"status": "no_posts", "fresh": False, "last_post_age_days": None}
        return {"status": "fresh", "fresh": True, "last_post_age_days": 3.0}

    summary = smos.sync_manual_outreach_sheet(
        db_path=db_path,
        direct_x_path=direct_x_path,
        freshness_budget_usd=0.25,
        token="test-token",
        http_fn=fake_http,
        freshness_fn=fake_freshness,
    )

    assert summary["ok"] is True
    assert summary["skipped_stale"] == 2  # trackcal_stale + propfunded_noposts
    assert summary["added_by_tab"] == {
        smos.TAB_WA_NON_US: 1,  # GlowSkin UAE (+971)
        smos.TAB_WA_US: 1,      # TrackCal AI (+1)
        smos.TAB_LINKEDIN: 1,   # GlowSkin UAE (/in/sara-almaktoum)
        smos.TAB_X: 1,          # glowskin_fresh (existing_handle skipped, archived_stale_handle skipped, stale/noposts filtered)
        smos.TAB_IG: 1,         # glowskin_fresh
        smos.TAB_EMAIL: 3,      # sara@glowskin.ae, growth@trackcal.app, liam@propfundedx.com (info@ and noreply@ dropped)
    }

    # Team row on X (Twitter) must stay intact as row index 1
    assert tab_values[smos.TAB_X][1][0] is True
    assert tab_values[smos.TAB_X][1][1] == "Написал"
    assert tab_values[smos.TAB_X][2][10] == "https://x.com/glowskin_fresh"
    assert "[post: 3d ago]" in tab_values[smos.TAB_X][2][13]

    # Verify Email summary row added before ИТОГО with shifted SUM range
    sv = tab_values[smos.SUMMARY_TAB_NAME]
    assert sv[9][0] == smos.TAB_EMAIL
    assert sv[10][0] == "ИТОГО по вкладкам"
    assert sv[10][1] == "=SUM(B5:B10)"

    # Verify zero legacy branding and zero em-dash in generated messages
    for tab_name in smos.ALL_SYNC_TABS:
        for row in tab_values[tab_name][1:]:
            msg = str(row[14])
            assert "creatoros" not in msg.lower()
            assert "—" not in msg

    # Second run must add 0 rows everywhere (idempotent)
    summary2 = smos.sync_manual_outreach_sheet(
        db_path=db_path,
        direct_x_path=direct_x_path,
        freshness_budget_usd=0.25,
        token="test-token",
        http_fn=fake_http,
        freshness_fn=fake_freshness,
    )
    assert all(v == 0 for v in summary2["added_by_tab"].values())


def test_sync_manual_outreach_sheet_cli_help_without_pythonpath() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, str(repo_root / "leadgen" / "sync_manual_outreach_sheet.py"), "--help"],
        cwd=str(repo_root),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
