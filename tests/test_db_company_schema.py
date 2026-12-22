from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from app import db as app_db
from leadgen import budget_guard as bg

EXPECTED_COMPANY_COLUMNS = {
    "domain",
    "name",
    "vertical",
    "geo",
    "freshness_passed",
    "freshness_json",
    "organic_gap_json",
    "budget_proof",
    "active_dm_count",
    "created_at",
    "updated_at",
}

EXPECTED_LEAD_COMPANY_COLUMNS = {
    "company_domain",
    "dm_slot",
    "email_verif_status",
    "online_score",
    "online_tier",
    "activity_json",
    "contacts_json",
    "best_channel",
    "whatsapp_verif_json",
}


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def test_init_db_fresh_creates_companies_and_lead_columns_idempotently(tmp_path: Path) -> None:
    conn = app_db.connect(tmp_path / "fresh.db")
    try:
        app_db.init_db(conn)
        app_db.init_db(conn)

        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "companies" in tables
        assert "bot_reply_drafts" in tables
        assert EXPECTED_COMPANY_COLUMNS.issubset(_table_columns(conn, "companies"))
        assert EXPECTED_LEAD_COMPANY_COLUMNS.issubset(_table_columns(conn, "leads"))

        domain = app_db.upsert_company(
            conn,
            {
                "domain": "https://www.ExampleBrand.com/products",
                "name": "Example Brand",
                "vertical": "Pet Supplements",
                "geo": "US",
                "freshness_passed": True,
                "freshness_json": {"active_ads": 18, "newest_ad_age_days": 4},
                "organic_gap_json": {"tiktok_median_views": 950},
                "budget_proof": "18 active US Meta ads",
                "active_dm_count": 2,
            },
        )
        assert domain == "examplebrand.com"
        row = conn.execute("SELECT * FROM companies WHERE domain = ?", (domain,)).fetchone()
        assert row is not None
        assert row["freshness_passed"] == 1
        assert row["active_dm_count"] == 2
        assert json.loads(row["freshness_json"])["active_ads"] == 18
        created_first = row["created_at"]

        app_db.upsert_company(
            conn,
            {
                "domain": "examplebrand.com",
                "name": "Example Brand Updated",
                "vertical": "Pet Supplements",
                "geo": "US",
                "freshness_passed": 1,
                "active_dm_count": 3,
            },
        )
        updated = conn.execute("SELECT * FROM companies WHERE domain = ?", (domain,)).fetchone()
        assert updated["name"] == "Example Brand Updated"
        assert updated["active_dm_count"] == 3
        assert updated["created_at"] == created_first

        with pytest.raises(ValueError):
            app_db.upsert_company(conn, {"domain": "   "})
    finally:
        conn.close()


def test_init_db_migrates_legacy_leads_table_without_company_columns(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    conn = app_db.connect(db_file)
    try:
        conn.execute(
            """
            CREATE TABLE accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                session_path TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                telegram_user_id INTEGER,
                username TEXT,
                name TEXT,
                phone TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                note TEXT,
                next_step TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO leads (name, status, created_at, updated_at)
            VALUES ('Legacy Lead', 'new', '2026-01-01T00:00:00', '2026-01-01T00:00:00')
            """
        )
        conn.commit()

        before_cols = _table_columns(conn, "leads")
        assert EXPECTED_LEAD_COMPANY_COLUMNS.isdisjoint(before_cols)

        app_db.init_db(conn)
        app_db.init_db(conn)

        after_cols = _table_columns(conn, "leads")
        assert EXPECTED_LEAD_COMPANY_COLUMNS.issubset(after_cols)
        assert EXPECTED_COMPANY_COLUMNS.issubset(_table_columns(conn, "companies"))
        row = conn.execute("SELECT name, dm_slot, online_score FROM leads").fetchone()
        assert row["name"] == "Legacy Lead"
        assert row["dm_slot"] is None
        assert row["online_score"] is None
    finally:
        conn.close()


def test_budget_guard_accepts_treg_sub_endpoints_and_apify_with_caps(tmp_path: Path) -> None:
    assert bg.DEFAULT_DAILY_CAP_USD == 5.0
    assert bg.DEFAULT_LOW_BALANCE_WARN_USD == 2.0
    assert bg.DEFAULT_LOW_BALANCE_STOP_USD == 0.50
    assert bg.DEFAULT_APOLLO_DAILY_CAP_USD == 3.50

    conn = app_db.connect(tmp_path / "budget.db")
    try:
        app_db.init_db(conn)
        day = "2026-12-20"
        entries = [
            ("treg", "treg.meta-ads.library.search", "brand-a.com", 0.0015, True),
            ("blitzapi.people.email.find", "blitzapi.people.email.find", "dm1@brand-a.com", 0.001, True),
            ("millionverifier.people.email.verify", "millionverifier.people.email.verify", "dm1@brand-a.com", 0.00178, True),
            ("bounceban.people.email.verify.waterfall", "bounceban.people.email.verify.waterfall", "dm2@brand-a.com", 0.004, True),
            ("treg.linkedin.user.posts", "treg.linkedin.user.posts", "li:dm1", 0.00099, True),
            ("hlrlookup.people.phone.validate", "hlrlookup.people.phone.validate", "+14155550199", 0.0, True),
            ("anyapi.x.search.posts", "anyapi.x.search.posts", "x:dm1", 0.00039, True),
            ("serper.web.search", "serper.web.search", "ats:ugc", 0.001, True),
            ("apify", "apify.whop.content_rewards", "whop:batch", 0.015, True),
        ]
        for prov, endpoint, key, cost, hit in entries:
            bg.record_enrichment_spend(
                conn,
                provider=prov,
                endpoint=endpoint,
                lead_key=key,
                cost_usd=cost,
                hit=hit,
                day=day,
            )

        expected_total = round(sum(item[3] for item in entries), 6)
        assert bg.get_daily_enrichment_spend(conn, day=day) == pytest.approx(expected_total, abs=1e-6)
        assert bg.get_daily_enrichment_spend(conn, day=day, provider="apify") == pytest.approx(0.015, abs=1e-6)
        assert bg.get_daily_enrichment_spend(
            conn, day=day, provider="blitzapi.people.email.find"
        ) == pytest.approx(0.001, abs=1e-6)

        assert bg.normalize_billing_provider("blitzapi.people.email.find") == "treg"
        assert bg.normalize_billing_provider("millionverifier.people.email.verify") == "treg"
        assert bg.normalize_billing_provider("bounceban.people.email.verify.waterfall") == "treg"
        assert bg.normalize_billing_provider("treg.meta-ads.library.search") == "treg"
        assert bg.normalize_billing_provider("treg.linkedin.user.posts") == "treg"
        assert bg.normalize_billing_provider("hlrlookup.people.phone.validate") == "treg"
        assert bg.normalize_billing_provider("anyapi.x.search.posts") == "treg"
        assert bg.normalize_billing_provider("serper.web.search") == "treg"
        assert bg.normalize_billing_provider("apify") == "apify"

        # If only monid is down, treg sub-endpoints and apify stay allowed under cap.
        bg._kv_set(conn, bg._provider_balance_stop_kv_key("monid", day), "low_balance_stop: monid_balance_unavailable")
        bg._kv_set(conn, bg._balance_stop_kv_key(day), "low_balance_stop: monid_balance_unavailable")
        cfg = {"daily_budget_cap_usd": 0.10}
        for prov in (
            "treg",
            "blitzapi.people.email.find",
            "millionverifier.people.email.verify",
            "bounceban.people.email.verify.waterfall",
            "treg.meta-ads.library.search",
            "treg.linkedin.user.posts",
            "hlrlookup.people.phone.validate",
            "anyapi.x.search.posts",
            "serper.web.search",
            "apify",
        ):
            ok, reason = bg.check_and_reserve_budget(conn, provider=prov, estimated_cost=0.01, cfg=cfg, day=day)
            assert ok, f"Expected {prov} allowed when only monid is stopped, got {reason}"

        # Cap enforcement still blocks exceeding daily_budget_cap_usd.
        ok_cap, reason_cap = bg.check_and_reserve_budget(conn, provider="apify", estimated_cost=0.09, cfg=cfg, day=day)
        assert not ok_cap
        assert "daily_budget_cap_would_exceed" in reason_cap

        state_monid_down = bg.EnrichmentBudgetState(
            day=day,
            spent_usd=0.02,
            daily_cap_usd=5.0,
            treg_balance_usd=1.27,
            monid_balance_usd=None,
            paid_allowed=False,
            alert_sent=False,
            stop_reason="monid_balance_unavailable",
        )
        assert bg.is_provider_paid_allowed(state_monid_down, "blitzapi.people.email.find") is True
        assert bg.is_provider_paid_allowed(state_monid_down, "apify") is True
        assert bg.is_provider_paid_allowed(state_monid_down, "monid") is False
    finally:
        conn.close()


def test_canary10_spend_guard_and_vein_a_filters(tmp_path: Path) -> None:
    import importlib.util

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "run_canary10_leadgen.py"
    spec = importlib.util.spec_from_file_location("run_canary10_leadgen", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    # SpendGuard enforces hard cap and passes X-Treg-Route-Max-Cost only for treg.* routed endpoints.
    seen_calls: list[tuple[str, dict | None]] = []

    def fake_treg(endpoint, *, method=None, data=None, query=None, headers=None, timeout=60):
        seen_calls.append((endpoint, headers))
        cost = 0.0 if endpoint.startswith("apollo.people.search") else 0.002
        return 200, {"ok": True}, cost

    guard = mod.SpendGuard(max_budget_usd=0.0028, _underlying_call=fake_treg)
    st1, _b1, c1 = guard.call_with_cost("treg.meta-ads.library.search", method="POST", data={"q": "dog joint"})
    assert st1 == 200 and c1 == pytest.approx(0.002)
    assert seen_calls[0][1] is not None and "X-Treg-Route-Max-Cost" in seen_calls[0][1]
    st2, _b2, c2 = guard.call_with_cost("serper.web.search", method="POST", data={"q": "ugc"})
    assert st2 is None and c2 == 0.0 and guard.blocked_calls == 1

    # Free endpoints stay callable when remaining is small and below paid estimate.
    st3, _b3, _c3 = guard.call_with_cost("apollo.people.search", method="POST", data={})
    assert st3 == 200
    assert seen_calls[1][1] is None

    # Refuse writing inside prod or sessions dir.
    with pytest.raises(ValueError):
        mod._validate_out_dir(Path("/opt/crmtg/canary"))
    with pytest.raises(ValueError):
        mod._validate_out_dir(tmp_path / "sessions")

    # Vein A excludes games, megacorps, and huge apps while keeping mid-market consumer apps.
    def fake_http(url: str):
        if "top-grossing" in url or "topgrossingapplications" in url:
            return {
                "feed": {
                    "entry": [
                        {"id": {"attributes": {"im:id": "111"}}, "category": {"attributes": {"label": "Games"}}},
                        {"id": {"attributes": {"im:id": "222"}}, "category": {"attributes": {"label": "Health & Fitness"}}},
                        {"id": {"attributes": {"im:id": "333"}}, "category": {"attributes": {"label": "Lifestyle"}}},
                    ]
                }
            }
        return {
            "results": [
                {
                    "trackId": 222,
                    "trackName": "Spotify",
                    "sellerName": "Spotify AB",
                    "sellerUrl": "https://spotify.com",
                    "primaryGenreName": "Health & Fitness",
                    "userRatingCount": 5000,
                },
                {
                    "trackId": 333,
                    "trackName": "PrayerHabit",
                    "sellerName": "PrayerHabit Labs",
                    "sellerUrl": "https://prayerhabit.app",
                    "primaryGenreName": "Lifestyle",
                    "userRatingCount": 4200,
                },
            ]
        }

    apps = mod.discover_vein_a_apps(http_get_json_fn=fake_http)
    assert [a["domain"] for a in apps] == ["prayerhabit.app"]

    # Markdown renderer includes Russian columns & honest phone verdict.
    md = mod._render_canary10_markdown(
        {
            "generated_at": "2026-12-20T23:45:00Z",
            "dry_run_discovery": True,
            "max_budget_usd": 0.85,
            "budget_halted": False,
            "balance_before_usd": 1.27,
            "balance_after_usd": 1.27,
            "balance_delta_usd": 0.0,
            "tracked_spend_usd": 0.0,
            "funnel": {"candidates_raw": 1, "fresh_passed": 1, "qualified_companies": 1, "total_dms": 2},
            "companies": [
                {
                    "vein": "A_app_store",
                    "company_name": "PrayerHabit",
                    "domain": "prayerhabit.app",
                    "vertical": "Lifestyle",
                    "freshness": {"budget_proof": "4200 ratings, updated 5d ago", "organic_gap": "TikTok <2K median views"},
                    "decision_makers": [
                        {
                            "name": "Alex Doe",
                            "role": "Founder",
                            "online_score": 65,
                            "online_tier": "HOT_ACTIVE",
                            "contacts": {
                                "email": "alex@prayerhabit.app",
                                "email_verif_status": "valid",
                                "linkedin": "https://linkedin.com/in/alex",
                                "phone_e164": "+14155550199",
                                "whatsapp_verif": {"phone_e164": "+14155550199", "carrier_type": "mobile", "is_mobile": True, "wa_check_status": "pending_wa_probe"},
                            },
                        },
                        {
                            "name": "Sam Lee",
                            "role": "Head of Growth",
                            "online_score": 50,
                            "online_tier": "ACTIVE",
                            "contacts": {"email": "sam@prayerhabit.app", "email_verif_status": "catchall_verified_bb"},
                        },
                    ],
                    "cost_usd": 0.0123,
                }
            ],
            "tg_report_md": "data/canary10/top_tg_chats.md",
            "tg_candidates_count": 40,
        }
    )
    assert "PrayerHabit" in md
    assert "MOBILE(pending_wa_probe)" in md
    assert "Verified Mobile / WA вердикт" in md
