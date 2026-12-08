from __future__ import annotations

import json
from pathlib import Path
import sys

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from app.db import connect, init_db, utc_now
from leadgen import export_manual_social_sheet as exp


def test_deterministic_icp_filter_blocks_non_icp_and_keeps_verified_brands() -> None:
    db_rows = [
        # Keep: GCC WA D2C
        {
            "id": 1902,
            "segment": "social_manual",
            "status": "new",
            "lead_source": "treg_apollo",
            "company": "The Giving Movement",
            "name": "Rania Khatib",
            "company_domain": "thegivingmovement.com",
            "phone": "+971509810588",
            "email": "rania@thegivingmovement.com",
            "manual_action_url": "https://wa.me/971509810588",
            "description": "Dubai sustainable activewear D2C brand",
        },
        # Keep: X trading app
        {
            "id": 1925,
            "segment": "social_manual",
            "status": "new",
            "lead_source": "meta_ads",
            "company": "TradeStaq",
            "name": "TradeStaq",
            "company_domain": "tradestaq.com",
            "manual_action_url": "https://x.com/tradestaq",
            "description": "Automated crypto and stock trading platform",
        },
        # Keep: Instagram skincare D2C
        {
            "id": 1922,
            "segment": "social_manual",
            "status": "new",
            "lead_source": "tiktok_ads",
            "company": "Medicube",
            "name": "medicube",
            "company_domain": "medicube.global",
            "manual_action_url": "https://instagram.com/medicube_global_official",
            "description": "Korean skincare D2C brand running TikTok video ads",
        },
        # Reject: OFM
        {
            "id": 9001,
            "segment": "social_manual",
            "status": "new",
            "lead_source": "meta_ads",
            "company": "Luna Management",
            "manual_action_url": "https://instagram.com/lunamanagement",
            "description": "OFM and OnlyFans creator management agency",
        },
        # Reject: Agency
        {
            "id": 9002,
            "segment": "vacancy_assisted",
            "status": "new",
            "lead_source": "linkedin_jobs",
            "company": "Razorfish",
            "company_domain": "publicis.com",
            "phone": "+13125550199",
            "description": "Advertising agency hiring strategist",
        },
        # Reject: Megacorp
        {
            "id": 9003,
            "segment": "social_manual",
            "status": "lost",
            "lead_source": "meta_ads",
            "company": "Victoria's Secret",
            "company_domain": "victoriassecret.com",
            "manual_action_url": "https://x.com/victoriassecret",
            "description": "Global lingerie retailer",
        },
        # Reject: Competitor
        {
            "id": 9004,
            "segment": "social_manual",
            "status": "lost",
            "lead_source": "treg_apollo",
            "company": "Lightricks",
            "company_domain": "lightricks.com",
            "manual_action_url": "https://x.com/lightricks",
            "description": "AI video and photo editing apps",
        },
        # Reject: Excluded client @Dangerousmictor3000 / Olympost
        {
            "id": 9005,
            "segment": "social_manual",
            "status": "new",
            "lead_source": "Other",
            "company": "Olympost",
            "name": "Viktor",
            "username": "Dangerousmictor3000",
            "phone": "+447700900111",
        },
    ]
    jsonl_rows = [
        {
            "company": "HabitKit",
            "founder_name": "Sebastian Roehl",
            "project_url": "https://habitkit.app",
            "x_url": "https://x.com/SebastianRoehl",
            "source": "app_stores",
            "description": "iOS habit tracker subscription app",
        },
        # Duplicate of The Giving Movement -> skipped
        {
            "company": "The Giving Movement",
            "project_url": "https://thegivingmovement.com",
            "x_url": "https://x.com/givingmovement",
            "source": "meta_ads",
        },
    ]

    kept, stats = exp.deterministic_icp_filter(db_rows, jsonl_rows)
    companies = [r["company"] for r in kept]
    assert companies == ["The Giving Movement", "HabitKit", "TradeStaq", "Medicube"]
    assert kept[0]["channel"] == "WA (Non-US)"
    assert kept[0]["contact_url"] == "https://wa.me/971509810588"
    assert kept[1]["channel"] == "X"
    assert kept[2]["channel"] == "X"
    assert kept[3]["channel"] == "Instagram"
    assert stats["reject_excluded_client"] == 1
    assert stats["reject_ofm_or_adult"] == 1
    assert stats["reject_agency_or_recruiter"] == 1
    assert stats["reject_megacorp"] == 1
    assert stats["reject_ai_ugc_competitor"] == 1


def test_run_export_with_llm_verification_and_sheet_write(tmp_path: Path) -> None:
    db_path = tmp_path / "crm_export.db"
    conn = connect(db_path)
    init_db(conn)
    now = utc_now()
    conn.execute(
        """
        INSERT INTO leads (segment, status, lead_source, company, name, company_domain, phone, email, manual_action_url, description, created_at, updated_at)
        VALUES
          ('social_manual', 'new', 'treg_apollo', 'BeautyStat Cosmetics', 'Ron Robinson', 'beautystat.com', '+16465546421', 'ron@beautystat.com', 'https://wa.me/16465546421', 'Patented skincare D2C brand', ?, ?),
          ('social_manual', 'new', 'meta_ads', 'Boring B2B Forklifts', 'Bob', 'boringforklifts.com', '+447700900222', 'bob@boringforklifts.com', 'https://wa.me/447700900222', 'Industrial warehouse forklift parts', ?, ?),
          ('social_manual', 'talking', 'meta_ads', 'AlreadyTalkingBrand', 'Alice', 'alreadytalking.com', '+971501112233', 'a@alreadytalking.com', 'https://wa.me/971501112233', 'Beauty brand already talking', ?, ?)
        """,
        (now, now, now, now, now, now),
    )
    conn.commit()
    conn.close()

    jsonl_path = tmp_path / "direct_x_leads.jsonl"
    jsonl_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "company": "HabitKit",
                        "founder_name": "Sebastian Roehl",
                        "project_url": "https://habitkit.app",
                        "x_url": "https://x.com/SebastianRoehl",
                        "source": "app_stores",
                    }
                ),
                # Already talking in DB -> must be excluded via load_already_contacted_keys
                json.dumps(
                    {
                        "company": "AlreadyTalkingBrand",
                        "project_url": "https://alreadytalking.com",
                        "x_url": "https://x.com/alreadytalking",
                        "source": "meta_ads",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    def fake_llm(messages, **_kw):
        user_txt = messages[1]["content"]
        items = json.loads(user_txt.split("Verify these candidates:\n", 1)[1])
        out = []
        for it in items:
            if it["company"] == "Boring B2B Forklifts":
                out.append(
                    {
                        "cand_id": it["cand_id"],
                        "is_real_icp": False,
                        "reject_reason": "B2B industrial warehouse equipment",
                    }
                )
            else:
                out.append(
                    {
                        "cand_id": it["cand_id"],
                        "is_real_icp": True,
                        "tier": "Tier-1",
                        "category": "Consumer App / SaaS" if it["company"] == "HabitKit" else "D2C / E-com",
                        "why_icp": "Целевой бренд с потребностью в коротком видео",
                        # Include an em-dash intentionally to verify humanizer strips it
                        "first_touch": f"Hey,\n\nSaw {it['company']} — scaling paid ads gets pricey. We run SoftUGC: AI short-form on our owned account network (183.5M views in 90 days, 13-40x cheaper than clippers). Want to see 3 demo reels for {it['company']}?",
                    }
                )
        return json.dumps(out, ensure_ascii=False), "mock-model"

    api_calls: list[tuple[str, str, dict | None]] = []

    def fake_http(method: str, url: str, _token: str, body: dict | None):
        api_calls.append((method, url, body))
        if method == "GET":
            return {"properties": {"title": "CRM"}, "sheets": [{"properties": {"sheetId": 1, "title": "X"}}]}
        if method == "POST" and url.endswith(":batchUpdate") and body and "addSheet" in body["requests"][0]:
            return {"replies": [{"addSheet": {"properties": {"sheetId": 777}}}]}
        if method == "PUT":
            return {"updatedCells": len(body["values"]) * len(exp.SHEET_HEADERS)}
        return {}

    res = exp.run_export(
        db_path=db_path,
        direct_x_jsonl=jsonl_path,
        dry_run=False,
        check_freshness=False,
        llm_chat_fn=fake_llm,
        http_fn=fake_http,
        token="test-tok",
    )

    assert res["stats"]["llm_verified"] == 2
    assert res["stats"]["llm_rejected"] == 1
    assert res["stats"]["skip_already_contacted_in_db"] == 1
    assert res["export"]["written_rows"] == 2
    assert res["export"]["sheet_id"] == 777

    put_call = [b for m, _u, b in api_calls if m == "PUT"][0]
    written_rows = put_call["values"]
    assert written_rows[0] == exp.SHEET_HEADERS
    assert [r[9] for r in written_rows[1:]] == ["HabitKit", "BeautyStat Cosmetics"]
    for row in written_rows[1:]:
        assert row[0] is False
        assert row[1] == "Не писал"
        assert "—" not in row[14]
        assert "--" not in row[14]
        assert "SoftUGC" in row[14]


def test_standalone_outreacher_spreadsheet_checkboxes_dropdowns_and_json_roundtrip(tmp_path: Path) -> None:
    verified_json = tmp_path / "verified.json"
    # Test --from-verified-json + standalone spreadsheet creation
    verified_payload = {
        "ok": True,
        "stats": {"raw_input": 2, "llm_verified": 1, "llm_rejected": 1},
        "verified": [
            {
                "channel": "X",
                "tier": "🟢 Tier-1",
                "geo": "Global",
                "category": "Consumer App / SaaS",
                "company": "=EvilBrand",
                "person_name": "Jane Doe",
                "role": "Founder",
                "website": "https://habitkit.app",
                "contact_url": "https://x.com/jane_doe",
                "source": "app_stores",
                "why_icp": "Мобильное приложение с подпиской",
                "first_touch": "Hey Jane, saw HabitKit. Want 3 SoftUGC demo reels?",
            }
        ],
        "rejected": [{"company": "BadCo", "channel": "X", "reject_reason": "agency"}],
    }
    verified_json.write_text(json.dumps(verified_payload, ensure_ascii=False), encoding="utf-8")

    calls: list[tuple[str, str, dict | None]] = []

    def fake_http(method: str, url: str, _token: str, body: dict | None):
        calls.append((method, url, body))
        if method == "POST" and url == "https://sheets.googleapis.com/v4/spreadsheets":
            return {
                "spreadsheetId": "new-standalone-sheet-123",
                "sheets": [
                    {"properties": {"sheetId": 10, "title": exp.DEFAULT_TAB_NAME}},
                    {"properties": {"sheetId": 20, "title": exp.SUMMARY_TAB_NAME}},
                ],
            }
        if method == "PUT":
            return {"updatedCells": 16}
        return {}

    res = exp.run_export(
        from_verified_json=verified_json,
        create_title="SoftUGC — Ручной аутрич",
        dry_run=False,
        check_freshness=False,
        http_fn=fake_http,
        token="test-tok",
    )

    assert res["export"]["spreadsheet_id"] == "new-standalone-sheet-123"
    assert res["export"]["spreadsheet_url"] == "https://docs.google.com/spreadsheets/d/new-standalone-sheet-123/edit"
    assert res["export"]["written_rows"] == 1

    create_body = [b for m, u, b in calls if m == "POST" and u.endswith("/spreadsheets")][0]
    assert create_body["properties"]["locale"] == "en_US"
    assert [s["properties"]["title"] for s in create_body["sheets"]] == [exp.DEFAULT_TAB_NAME, exp.SUMMARY_TAB_NAME]

    puts = [(u, b) for m, u, b in calls if m == "PUT"]
    assert any("USER_ENTERED" in u and b["values"][1][0] is False and b["values"][1][9] == "'=EvilBrand" for u, b in puts)
    assert any("COUNTIF" in json.dumps(b, ensure_ascii=False) for _u, b in puts)

    batch_reqs = [b["requests"] for m, u, b in calls if m == "POST" and u.endswith(":batchUpdate")][0]
    has_checkbox = any(
        r.get("setDataValidation", {}).get("rule", {}).get("condition", {}).get("type") == "BOOLEAN"
        for r in batch_reqs
    )
    has_dropdown = any(
        r.get("setDataValidation", {}).get("rule", {}).get("condition", {}).get("type") == "ONE_OF_LIST"
        for r in batch_reqs
    )
    cf_formulas = [
        r["addConditionalFormatRule"]["rule"]["booleanRule"]["condition"]["values"][0]["userEnteredValue"]
        for r in batch_reqs
        if "addConditionalFormatRule" in r
    ]
    assert has_checkbox
    assert has_dropdown
    assert "=$A2=TRUE" in cf_formulas
    assert '=OR($B2="Отказ",$B2="Не ЦА")' in cf_formulas


def test_verify_candidates_salvages_truncated_json_and_splits_failed_batch() -> None:
    cands = [
        {
            "cand_id": f"c{i}",
            "channel": "X",
            "channel_rank": 1,
            "role_rank": 0,
            "geo": "Global",
            "company": f"Brand{i}",
            "domain": f"brand{i}.com",
            "website": f"https://brand{i}.com",
            "person_name": "Alex Founder",
            "role": "Founder",
            "email": "",
            "contact_url": f"https://x.com/brand{i}",
            "source": "meta_ads",
            "niche": "D2C",
            "description": "Consumer skincare brand",
        }
        for i in range(1, 5)
    ]

    calls: list[list[str]] = []

    def flaky_llm(messages, **_kw):
        items = json.loads(messages[1]["content"].split("Verify these candidates:\n", 1)[1])
        ids = [it["cand_id"] for it in items]
        calls.append(ids)
        if ids == ["c1", "c2", "c3", "c4"]:
            # Truncated JSON array containing complete c1 + c2 and a cut-off c3 tail
            truncated = (
                '[{"cand_id":"c1","is_real_icp":true,"tier":"Tier-1","category":"D2C / E-com","why_icp":"Skincare D2C","first_touch":"Hey, saw Brand1. SoftUGC runs AI short-form on our owned account network (183.5M views in 90 days, zero shoots, 13-40x cheaper than clippers). Want to see 3 demo reels for Brand1?"},'
                '{"cand_id":"c2","is_real_icp":false,"reject_reason":"Not consumer ICP","tier":"","category":"","why_icp":"","first_touch":""},'
                '{"cand_id":"c3","is_real_icp":true,"first_touch":"unterminated string cut off'
            )
            return truncated, "mock-trunc"
        # Retry on missing subset ['c3', 'c4'] succeeds cleanly
        return (
            json.dumps(
                [
                    {
                        "cand_id": cid,
                        "is_real_icp": True,
                        "tier": "Tier-2",
                        "category": "D2C / E-com",
                        "why_icp": "D2C бренд",
                        "first_touch": f"Hey, saw {cid}. SoftUGC runs AI short-form on our owned account network (183.5M views in 90 days, zero shoots, 13-40x cheaper than clippers). Want to see 3 demo reels for {cid}?",
                    }
                    for cid in ids
                ]
            ),
            "mock-ok",
        )

    verified, rejected = exp.verify_candidates_with_llm(cands, batch_size=4, llm_chat_fn=flaky_llm)
    assert calls == [["c1", "c2", "c3", "c4"], ["c3", "c4"]]
    assert [v["cand_id"] for v in verified] == ["c1", "c3", "c4"]
    assert len(rejected) == 1
    assert rejected[0]["cand_id"] == "c2"
