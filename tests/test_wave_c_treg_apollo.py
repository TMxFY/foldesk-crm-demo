from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from leadgen.treg_apollo_vein import (
    BULK_ENRICH_BATCH_SIZE,
    COST_BULK_ENRICH_BATCH_USD,
    COST_BULK_ENRICH_PER_PERSON_USD,
    COST_COMPANIES_SEARCH_USD,
    DEFAULT_VERTICALS,
    ENDPOINT_COMPANIES_SEARCH,
    ENDPOINT_PEOPLE_BULK_ENRICH,
    ENDPOINT_PEOPLE_SEARCH,
    TARGET_LPR_TITLES,
    build_bulk_enrich_payload,
    build_company_search_payload,
    collect_treg_apollo_leads,
    is_agency_or_recruiting_company,
    main as cli_main,
    resolve_verticals,
    sanitize_personal_tg_username,
    score_lpr_title,
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_five_locked_verticals_end_to_end_and_canonical_schema(tmp_path: Path) -> None:
    """Covers all 5 locked SoftUGC verticals, 3-stage funnel, cost tracking, and canonical JSONL schema."""
    companies_by_marker: dict[str, list[dict[str, Any]]] = {
        "shopify_plus": [
            {
                "id": "org_d2c_1",
                "name": "VelvetGlow Skincare",
                "primary_domain": "velvetglow.com",
                "website_url": "https://www.velvetglow.com",
                "industry": "cosmetics",
                "country": "United States",
                "city": "Los Angeles",
                "annual_revenue": 14_000_000,
                "annual_revenue_printed": "$14M",
                "estimated_num_employees": 65,
                "technology_names": ["Shopify Plus", "Klaviyo", "Triple Whale", "TikTok Pixel"],
                "short_description": "D2C clean skincare brand scaling short-form video acquisition.",
                "organization_headcount_six_month_growth": 0.18,
            }
        ],
        "revenuecat": [
            {
                "id": "org_ai_1",
                "name": "PulseNote AI",
                "primary_domain": "pulsenote.ai",
                "website_url": "https://pulsenote.ai",
                "industry": "consumer services",
                "country": "United Kingdom",
                "city": "London",
                "estimated_num_employees": 38,
                "current_technologies": [
                    {"uid": "revenuecat", "name": "RevenueCat"},
                    {"uid": "applovin", "name": "AppLovin"},
                    {"uid": "appsflyer", "name": "AppsFlyer"},
                ],
                "short_description": "iOS & Android AI voice note subscription app.",
            }
        ],
        "United Arab Emirates": [
            {
                "id": "org_gcc_1",
                "name": "Oud Maison",
                "primary_domain": "oudmaison.ae",
                "website_url": "https://oudmaison.ae",
                "industry": "retail",
                "country": "United Arab Emirates",
                "city": "Dubai",
                "estimated_num_employees": 48,
                "technology_names": ["Shopify Plus", "Klaviyo", "TikTok Pixel"],
                "short_description": "Luxury GCC fragrance brand across Dubai and Riyadh.",
            }
        ],
        "prop trading": [
            {
                "id": "org_prop_1",
                "name": "ApexPulse Funded",
                "primary_domain": "apexpulsefunded.com",
                "website_url": "https://apexpulsefunded.com",
                "industry": "financial services",
                "country": "Cyprus",
                "city": "Limassol",
                "estimated_num_employees": 85,
                "technology_names": ["AppsFlyer", "Adjust", "Mixpanel"],
                "short_description": "Global proprietary trading platform for futures and FX traders.",
            }
        ],
        "ton": [
            {
                "id": "org_crypto_1",
                "name": "TonVault Labs",
                "primary_domain": "tonvault.io",
                "website_url": "https://tonvault.io",
                "industry": "computer software",
                "country": "Singapore",
                "city": "Singapore",
                "estimated_num_employees": 30,
                "technology_names": ["Cloudflare", "Mixpanel", "Segment"],
                "short_description": "Self-custodial Web3 wallet and TON DeFi consumer product.",
            }
        ],
    }

    people_by_domain: dict[str, list[dict[str, Any]]] = {
        "velvetglow.com": [
            {
                "id": "p_d2c_1",
                "first_name": "Elena",
                "last_name_obfuscated": "Va***e",
                "title": "Head of Growth",
                "has_email": True,
                "organization": {"name": "VelvetGlow Skincare"},
            },
            {
                "id": "p_d2c_skip",
                "first_name": "Chris",
                "last_name_obfuscated": "Le*",
                "title": "Marketing Intern",
                "has_email": True,
                "organization": {"name": "VelvetGlow Skincare"},
            },
        ],
        "pulsenote.ai": [
            {
                "id": "p_ai_1",
                "first_name": "Marcus",
                "last_name_obfuscated": "Ch*n",
                "title": "Co-Founder & CEO",
                "has_email": True,
                "organization": {"name": "PulseNote AI"},
            }
        ],
        "oudmaison.ae": [
            {
                "id": "p_gcc_1",
                "first_name": "Tariq",
                "last_name_obfuscated": "Al***i",
                "title": "CMO",
                "has_email": True,
                "organization": {"name": "Oud Maison"},
            }
        ],
        "apexpulsefunded.com": [
            {
                "id": "p_prop_1",
                "first_name": "Lukas",
                "last_name_obfuscated": "No***k",
                "title": "VP Growth",
                "has_email": True,
                "organization": {"name": "ApexPulse Funded"},
            }
        ],
        "tonvault.io": [
            {
                "id": "p_crypto_1",
                "first_name": "Pavel",
                "last_name_obfuscated": "Or***v",
                "title": "Founder",
                "has_email": True,
                "organization": {"name": "TonVault Labs"},
            }
        ],
    }

    enriched_by_id: dict[str, dict[str, Any]] = {
        "p_d2c_1": {
            "id": "p_d2c_1",
            "first_name": "Elena",
            "last_name": "Vance",
            "name": "Elena Vance",
            "title": "Head of Growth",
            "email": "elena@velvetglow.com",
            "email_status": "verified",
            "linkedin_url": "https://www.linkedin.com/in/elena-vance-growth",
            "country": "United States",
            "city": "Los Angeles",
            "telegram": "@velvetglow_bot",  # Must NEVER leak into username!
        },
        "p_ai_1": {
            "id": "p_ai_1",
            "first_name": "Marcus",
            "last_name": "Chen",
            "name": "Marcus Chen",
            "title": "Co-Founder & CEO",
            "email": "marcus@pulsenote.ai",
            "email_status": "verified",
            "linkedin_url": "https://www.linkedin.com/in/marcus-chen-ai",
            "country": "United Kingdom",
            "city": "London",
        },
        "p_gcc_1": {
            "id": "p_gcc_1",
            "first_name": "Tariq",
            "last_name": "Al-Mansoori",
            "name": "Tariq Al-Mansoori",
            "title": "CMO",
            "email": "tariq@oudmaison.ae",
            "email_status": "verified",
            "linkedin_url": "https://www.linkedin.com/in/tariq-al-mansoori",
            "country": "United Arab Emirates",
            "city": "Dubai",
            "telegram_username": "https://t.me/s/oudmaison_official",  # Public channel: must NEVER enter username!
        },
        "p_prop_1": {
            "id": "p_prop_1",
            "first_name": "Lukas",
            "last_name": "Novak",
            "name": "Lukas Novak",
            "title": "VP Growth",
            "email": "lukas@apexpulsefunded.com",
            "email_status": "verified",
            "linkedin_url": "https://www.linkedin.com/in/lukas-novak-prop",
            "country": "Cyprus",
        },
        "p_crypto_1": {
            "id": "p_crypto_1",
            "first_name": "Pavel",
            "last_name": "Orlov",
            "name": "Pavel Orlov",
            "title": "Founder",
            "email": "pavel@tonvault.io",
            "email_status": "verified",
            "linkedin_url": "https://www.linkedin.com/in/pavel-orlov-ton",
            "country": "Singapore",
            "telegram_username": "@pavel_tonvault",
        },
    }

    calls: list[tuple[str, dict[str, Any]]] = []
    cost_events: list[dict[str, Any]] = []

    def mock_treg(endpoint: str, *, method: str = "POST", data: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = data or {}
        calls.append((endpoint, payload))
        if endpoint == ENDPOINT_COMPANIES_SEARCH:
            techs = payload.get("currently_using_any_of_technology_uids") or []
            locs = payload.get("organization_locations") or []
            kws = payload.get("q_organization_keyword_tags") or []
            if "United Arab Emirates" in locs:
                return {"organizations": companies_by_marker["United Arab Emirates"]}
            if "shopify_plus" in techs:
                assert payload.get("revenue_range", {}).get("min") == 6_000_000
                return {"organizations": companies_by_marker["shopify_plus"]}
            if "revenuecat" in techs:
                return {"organizations": companies_by_marker["revenuecat"]}
            if "prop trading" in kws:
                return {"organizations": companies_by_marker["prop trading"]}
            if "ton" in kws:
                return {"organizations": companies_by_marker["ton"]}
            return {"organizations": []}

        if endpoint == ENDPOINT_PEOPLE_SEARCH:
            assert set(TARGET_LPR_TITLES).issubset(set(payload.get("person_titles") or []))
            dom = (payload.get("q_organization_domains_list") or [""])[0]
            return {"people": people_by_domain.get(dom, [])}

        if endpoint == ENDPOINT_PEOPLE_BULK_ENRICH:
            details = payload.get("details") or []
            assert 1 <= len(details) <= BULK_ENRICH_BATCH_SIZE
            for d in details:
                # Obfuscated last names with '*' must never be forwarded
                assert "*" not in str(d.get("last_name") or "")
            return {"matches": [enriched_by_id.get(d.get("id", "")) for d in details]}

        raise AssertionError(f"Unexpected treg endpoint: {endpoint}")

    def record_cost(**kwargs: Any) -> None:
        cost_events.append(kwargs)

    out_path = tmp_path / "treg_apollo.jsonl"
    seen_path = tmp_path / "treg_apollo_seen.json"

    res = collect_treg_apollo_leads(
        out_path,
        seen_path,
        limit=40,
        treg_fn=mock_treg,
        budget_guard_fn=lambda provider, endpoint, est: True,
        cost_record_fn=record_cost,
    )

    assert set(res.keys()) == {
        "collected",
        "companies_found",
        "people_enriched",
        "cost_usd",
        "skipped_budget",
        "output_path",
    }
    assert res["collected"] == 5
    assert res["companies_found"] == 5
    assert res["people_enriched"] == 5
    assert res["skipped_budget"] is False
    assert res["output_path"] == str(out_path)
    # 5 company search pages ($0.026 each) + 5 matched people ($0.026 each) = $0.260 (people.search is FREE)
    expected_cost = round(5 * COST_COMPANIES_SEARCH_USD + 5 * COST_BULK_ENRICH_PER_PERSON_USD, 6)
    assert res["cost_usd"] == expected_cost

    # Free people.search must never record paid spend
    recorded_endpoints = [ev["endpoint"] for ev in cost_events]
    assert ENDPOINT_PEOPLE_SEARCH not in recorded_endpoints
    assert recorded_endpoints.count(ENDPOINT_COMPANIES_SEARCH) == 5
    assert recorded_endpoints.count(ENDPOINT_PEOPLE_BULK_ENRICH) == 1

    rows = _read_jsonl(out_path)
    assert len(rows) == 5
    by_vertical = {r["vertical"]: r for r in rows}
    assert set(by_vertical.keys()) == set(DEFAULT_VERTICALS)

    for row in rows:
        assert row["lead_source"] == "treg_apollo"
        assert row["segment"] == "whale"
        assert row["email"]
        assert row["linkedin_url"].startswith("https://www.linkedin.com/in/")
        assert row["website"].startswith("https://")
        assert row["company"]
        assert row["name"]
        assert row["title"]
        assert isinstance(row["tech_stack"], list) and len(row["tech_stack"]) >= 2
        assert row["geo"]

    # Sacred Private-DM-Only check: bots & channels stripped, clean personal handle preserved
    assert by_vertical["d2c_ecom"]["username"] == ""
    assert by_vertical["d2c_ecom"]["geo"] == "US"
    assert "Shopify Plus" in by_vertical["d2c_ecom"]["tech_stack"]
    assert "Triple Whale" in by_vertical["d2c_ecom"]["tech_stack"]

    assert by_vertical["consumer_ai_apps"]["geo"] == "GB"
    assert "RevenueCat" in by_vertical["consumer_ai_apps"]["tech_stack"]
    assert "AppLovin" in by_vertical["consumer_ai_apps"]["tech_stack"]

    assert by_vertical["gcc_mena"]["username"] == ""
    assert by_vertical["gcc_mena"]["geo"] == "AE"

    assert by_vertical["prop_fintech_igaming"]["geo"] == "CY"
    assert by_vertical["crypto_web3_ton"]["geo"] == "SG"
    assert by_vertical["crypto_web3_ton"]["username"] == "pavel_tonvault"


def test_agency_consultancy_recruiting_drop_and_false_positive_protection(tmp_path: Path) -> None:
    """Rejects agencies, consultancies, and recruiting firms while keeping real product brands."""
    # Direct unit checks
    assert is_agency_or_recruiting_company({"name": "ScaleRocket Marketing Agency", "industry": "marketing and advertising"})[0]
    assert is_agency_or_recruiting_company({"name": "Northstar Consulting", "industry": "management consulting"})[0]
    assert is_agency_or_recruiting_company({"name": "HirePeak Recruiting", "industry": "staffing and recruiting"})[0]
    assert is_agency_or_recruiting_company(
        {"name": "NovaBrand", "industry": "internet", "short_description": "We help brands scale via our full-service creative agency."}
    )[0]
    # Real D2C brand mentioning "without an agency" must NOT be falsely dropped
    assert not is_agency_or_recruiting_company(
        {
            "name": "PureVita Nutrition",
            "industry": "health, wellness and fitness",
            "short_description": "Direct-to-consumer supplement brand scaling ads without an agency.",
        }
    )[0]

    # End-to-end filtering through collect_treg_apollo_leads (pre-search AND post-enrich)
    def mock_treg(endpoint: str, *, method: str = "POST", data: dict[str, Any] | None = None) -> dict[str, Any]:
        if endpoint == ENDPOINT_COMPANIES_SEARCH:
            return {
                "organizations": [
                    {
                        "id": "org_ag_1",
                        "name": "HyperScale UGC Agency",
                        "primary_domain": "hyperscaleagency.com",
                        "industry": "marketing and advertising",
                        "technology_names": ["Shopify Plus", "Klaviyo"],
                    },
                    {
                        "id": "org_rec_1",
                        "name": "Apex Talent Recruiting",
                        "primary_domain": "apextalent.co",
                        "industry": "staffing and recruiting",
                        "technology_names": ["Klaviyo"],
                    },
                    {
                        "id": "org_cons_1",
                        "name": "Stratos Growth Consulting",
                        "primary_domain": "stratosconsulting.io",
                        "industry": "management consulting",
                        "technology_names": ["Triple Whale"],
                    },
                    {
                        "id": "org_disguised",
                        "name": "BrightLeaf",
                        "primary_domain": "brightleaf.io",
                        "industry": "internet",
                        "technology_names": ["Shopify Plus"],
                    },
                    {
                        "id": "org_real",
                        "name": "PureVita Nutrition",
                        "primary_domain": "purevita.com",
                        "industry": "health, wellness and fitness",
                        "country": "United States",
                        "technology_names": ["Shopify Plus", "Klaviyo", "Triple Whale"],
                        "short_description": "D2C supplements brand scaling fast without an agency.",
                    },
                ]
            }
        if endpoint == ENDPOINT_PEOPLE_SEARCH:
            dom = ((data or {}).get("q_organization_domains_list") or [""])[0]
            assert dom in {"brightleaf.io", "purevita.com"}, f"Agency domain leaked to people.search: {dom}"
            if dom == "brightleaf.io":
                return {"people": [{"id": "p_disg", "first_name": "Sam", "title": "Founder", "has_email": True}]}
            return {
                "people": [
                    {"id": "p_bad_title", "first_name": "Alex", "title": "Executive Assistant to CEO", "has_email": True},
                    {"id": "p_former", "first_name": "Jordan", "title": "Former CEO", "has_email": True},
                    {"id": "p_real_1", "first_name": "Hannah", "title": "Head of Performance Marketing", "has_email": True},
                ]
            }
        if endpoint == ENDPOINT_PEOPLE_BULK_ENRICH:
            details = (data or {}).get("details") or []
            matches = []
            for d in details:
                if d["id"] == "p_disg":
                    # Enrichment reveals disguised company is actually a recruiting firm!
                    matches.append(
                        {
                            "id": "p_disg",
                            "name": "Sam Roe",
                            "title": "Founder",
                            "email": "sam@brightleaf.io",
                            "linkedin_url": "https://www.linkedin.com/in/sam-roe",
                            "organization": {
                                "name": "BrightLeaf Recruiting Agency",
                                "industry": "staffing and recruiting",
                            },
                        }
                    )
                elif d["id"] == "p_real_1":
                    matches.append(
                        {
                            "id": "p_real_1",
                            "name": "Hannah Brooks",
                            "title": "Head of Performance Marketing",
                            "email": "hannah@purevita.com",
                            "linkedin_url": "https://www.linkedin.com/in/hannah-brooks",
                            "country": "United States",
                        }
                    )
            return {"matches": matches}
        raise AssertionError(endpoint)

    out_path = tmp_path / "filtered.jsonl"
    seen_path = tmp_path / "filtered_seen.json"
    res = collect_treg_apollo_leads(
        out_path,
        seen_path,
        verticals=["d2c_ecom"],
        treg_fn=mock_treg,
    )

    assert res["companies_found"] == 2  # only brightleaf + purevita passed pre-filter
    assert res["collected"] == 1  # disguised agency dropped post-enrich!
    rows = _read_jsonl(out_path)
    assert len(rows) == 1
    assert rows[0]["company"] == "PureVita Nutrition"
    assert rows[0]["email"] == "hannah@purevita.com"
    assert rows[0]["title"] == "Head of Performance Marketing"


def test_budget_cap_degradation_and_allow_paid_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verifies graceful degradation on allow_paid=False, env switch, budget cap, and HTTP 402."""
    called: list[str] = []

    def never_call_treg(endpoint: str, **kwargs: Any) -> dict[str, Any]:
        called.append(endpoint)
        return {}

    # 1. allow_paid=False -> 0 calls, skipped_budget=True
    out1 = tmp_path / "skip_flag.jsonl"
    res1 = collect_treg_apollo_leads(
        out1,
        tmp_path / "seen1.json",
        allow_paid=False,
        treg_fn=never_call_treg,
    )
    assert res1 == {
        "collected": 0,
        "companies_found": 0,
        "people_enriched": 0,
        "cost_usd": 0.0,
        "skipped_budget": True,
        "output_path": str(out1),
    }
    assert called == []
    assert out1.is_file()

    # 2. BUDGET_PAID_ALLOWED=0 env kill-switch -> 0 calls, skipped_budget=True
    monkeypatch.setenv("BUDGET_PAID_ALLOWED", "0")
    out2 = tmp_path / "skip_env.jsonl"
    res2 = collect_treg_apollo_leads(
        out2,
        tmp_path / "seen2.json",
        allow_paid=True,
        treg_fn=never_call_treg,
    )
    assert res2["skipped_budget"] is True
    assert res2["collected"] == 0
    assert called == []
    monkeypatch.delenv("BUDGET_PAID_ALLOWED", raising=False)

    # 3. Budget guard denies immediately -> 0 calls, skipped_budget=True
    out3 = tmp_path / "skip_guard.jsonl"
    res3 = collect_treg_apollo_leads(
        out3,
        tmp_path / "seen3.json",
        treg_fn=never_call_treg,
        budget_guard_fn=lambda provider, endpoint, est: (False, "daily_budget_cap_reached"),
    )
    assert res3["skipped_budget"] is True
    assert res3["collected"] == 0
    assert res3["cost_usd"] == 0.0
    assert called == []

    # 4. Mid-run budget cap: enough for 1 company search ($0.026) + 1 batch of 10 ($0.26) = $0.286, cap = $0.30
    spent = {"usd": 0.0}
    cap_usd = 0.30
    bulk_batches_seen: list[int] = []

    def tight_guard(provider: str, endpoint: str, est_cost: float) -> bool:
        return (spent["usd"] + est_cost) <= cap_usd + 1e-9

    def tight_record(*, provider: str, endpoint: str, lead_key: str, cost_usd: float, hit: bool) -> None:
        spent["usd"] = round(spent["usd"] + cost_usd, 6)

    def multi_company_treg(endpoint: str, *, method: str = "POST", data: dict[str, Any] | None = None) -> dict[str, Any]:
        if endpoint == ENDPOINT_COMPANIES_SEARCH:
            return {
                "organizations": [
                    {
                        "id": f"org_{i}",
                        "name": f"WhaleBrand{i}",
                        "primary_domain": f"whalebrand{i}.com",
                        "industry": "cosmetics",
                        "country": "United States",
                        "technology_names": ["Shopify Plus", "Klaviyo"],
                    }
                    for i in range(15)
                ]
            }
        if endpoint == ENDPOINT_PEOPLE_SEARCH:
            dom = ((data or {}).get("q_organization_domains_list") or [""])[0]
            idx = dom.replace("whalebrand", "").replace(".com", "")
            return {
                "people": [
                    {"id": f"p_{idx}", "first_name": f"Founder{idx}", "title": "CEO", "has_email": True}
                ]
            }
        if endpoint == ENDPOINT_PEOPLE_BULK_ENRICH:
            details = (data or {}).get("details") or []
            bulk_batches_seen.append(len(details))
            return {
                "matches": [
                    {
                        "id": d["id"],
                        "name": f"Alex {d['id']}",
                        "title": "CEO",
                        "email": f"{d['id']}@{d['domain']}",
                        "linkedin_url": f"https://www.linkedin.com/in/{d['id']}",
                        "country": "United States",
                    }
                    for d in details
                ]
            }
        raise AssertionError(endpoint)

    out4 = tmp_path / "mid_cap.jsonl"
    res4 = collect_treg_apollo_leads(
        out4,
        tmp_path / "seen4.json",
        limit=40,
        verticals=["d2c_ecom", "consumer_ai_apps"],
        treg_fn=multi_company_treg,
        budget_guard_fn=tight_guard,
        cost_record_fn=tight_record,
    )
    # 1st company search ($0.026) -> ok; 2nd company search ($0.026 -> $0.052) -> ok;
    # 1st bulk_enrich of 10 ($0.26 -> $0.312 > $0.30) -> blocked!
    assert res4["skipped_budget"] is True
    assert res4["cost_usd"] <= cap_usd + 1e-9
    assert bulk_batches_seen == []

    # Now with cap = $0.30 and 1 vertical: 1 company search ($0.026) + 1st batch of 10 ($0.26) = $0.286,
    # 2nd batch of 5 ($0.13 -> $0.416 > $0.30) blocked, preserving the first 10 enriched leads!
    spent["usd"] = 0.0
    bulk_batches_seen.clear()
    out5 = tmp_path / "partial_enrich.jsonl"
    res5 = collect_treg_apollo_leads(
        out5,
        tmp_path / "seen5.json",
        limit=40,
        verticals=["d2c_ecom"],
        treg_fn=multi_company_treg,
        budget_guard_fn=tight_guard,
        cost_record_fn=tight_record,
    )
    assert res5["skipped_budget"] is True
    assert res5["collected"] == 10
    assert res5["people_enriched"] == 10
    assert res5["cost_usd"] == round(COST_COMPANIES_SEARCH_USD + COST_BULK_ENRICH_BATCH_USD, 6)
    assert bulk_batches_seen == [10]
    assert len(_read_jsonl(out5)) == 10

    # 5. HTTP 402 out-of-balance from treg -> skipped_budget=True immediately
    out6 = tmp_path / "http402.jsonl"
    res6 = collect_treg_apollo_leads(
        out6,
        tmp_path / "seen6.json",
        verticals=["d2c_ecom", "gcc_mena"],
        treg_fn=lambda ep, **kw: (402, None, 0.0),
    )
    assert res6["skipped_budget"] is True
    assert res6["collected"] == 0
    assert res6["cost_usd"] == 0.0


def test_bulk_enrich_batching_of_10_and_limit_respect(tmp_path: Path) -> None:
    """Verifies apollo.people.bulk_enrich strictly batches in chunks of <= 10 (e.g. 25 -> [10, 10, 5])."""
    with pytest.raises(ValueError, match="at most 10"):
        build_bulk_enrich_payload([{"apollo_person_id": f"p_{i}"} for i in range(11)])

    batch_sizes: list[int] = []

    def mock_treg_25(endpoint: str, *, method: str = "POST", data: dict[str, Any] | None = None) -> tuple[int, dict[str, Any], float]:
        if endpoint == ENDPOINT_COMPANIES_SEARCH:
            orgs = [
                {
                    "id": f"org_{i}",
                    "name": f"AppScale{i}",
                    "primary_domain": f"appscale{i}.ai",
                    "industry": "computer software",
                    "country": "United States",
                    "technology_names": ["RevenueCat", "AppLovin"],
                }
                for i in range(25)
            ]
            return 200, {"organizations": orgs}, COST_COMPANIES_SEARCH_USD

        if endpoint == ENDPOINT_PEOPLE_SEARCH:
            dom = ((data or {}).get("q_organization_domains_list") or [""])[0]
            idx = dom.replace("appscale", "").replace(".ai", "")
            return (
                200,
                {
                    "people": [
                        {"id": f"p_{idx}", "first_name": f"Liam{idx}", "title": "Founder", "has_email": True}
                    ]
                },
                0.0,
            )

        if endpoint == ENDPOINT_PEOPLE_BULK_ENRICH:
            details = (data or {}).get("details") or []
            assert 1 <= len(details) <= 10
            batch_sizes.append(len(details))
            return (
                200,
                {
                    "matches": [
                        {
                            "id": d["id"],
                            "name": f"Liam {d['id']}",
                            "title": "Founder",
                            "email": f"liam.{d['id']}@{d['domain']}",
                            "linkedin_url": f"https://www.linkedin.com/in/liam-{d['id']}",
                            "country": "United States",
                        }
                        for d in details
                    ]
                },
                COST_BULK_ENRICH_BATCH_USD,
            )
        raise AssertionError(endpoint)

    out_path = tmp_path / "batch25.jsonl"
    seen_path = tmp_path / "batch25_seen.json"
    res = collect_treg_apollo_leads(
        out_path,
        seen_path,
        limit=40,
        verticals=["consumer_ai_apps"],
        treg_fn=mock_treg_25,
    )

    assert batch_sizes == [10, 10, 5]
    assert res["collected"] == 25
    assert res["companies_found"] == 25
    assert res["people_enriched"] == 25
    assert res["cost_usd"] == round(COST_COMPANIES_SEARCH_USD + 3 * COST_BULK_ENRICH_BATCH_USD, 6)
    assert len(_read_jsonl(out_path)) == 25

    # Verify limit=20 only runs 2 batches of [10, 10] and does not pay for a 3rd batch
    batch_sizes.clear()
    res_lim = collect_treg_apollo_leads(
        tmp_path / "batch20.jsonl",
        tmp_path / "batch20_seen.json",
        limit=20,
        verticals=["consumer_ai_apps"],
        treg_fn=mock_treg_25,
    )
    assert batch_sizes == [10, 10]
    assert res_lim["collected"] == 20


def test_seen_dedup_prevents_re_enriching_and_re_emitting(tmp_path: Path) -> None:
    """Verifies seen_path deduplicates across runs BEFORE spending paid bulk_enrich credits."""
    bulk_calls = 0

    def mock_treg(endpoint: str, *, method: str = "POST", data: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal bulk_calls
        if endpoint == ENDPOINT_COMPANIES_SEARCH:
            return {
                "organizations": [
                    {
                        "id": "org_dup_1",
                        "name": "Kinetix Wear",
                        "primary_domain": "kinetixwear.com",
                        "industry": "apparel & fashion",
                        "country": "United Kingdom",
                        "technology_names": ["Shopify Plus", "Klaviyo"],
                    }
                ]
            }
        if endpoint == ENDPOINT_PEOPLE_SEARCH:
            return {
                "people": [
                    {"id": "p_dup_1", "first_name": "Nina", "title": "CEO", "has_email": True},
                    {"id": "p_dup_2", "first_name": "Omar", "title": "Head of Marketing", "has_email": True},
                ]
            }
        if endpoint == ENDPOINT_PEOPLE_BULK_ENRICH:
            bulk_calls += 1
            details = (data or {}).get("details") or []
            return {
                "matches": [
                    {
                        "id": d["id"],
                        "name": f"{d['first_name']} Patel",
                        "title": "CEO" if d["id"] == "p_dup_1" else "Head of Marketing",
                        "email": f"{d['first_name'].lower()}@kinetixwear.com",
                        "linkedin_url": f"https://www.linkedin.com/in/{d['first_name'].lower()}-patel",
                        "country": "United Kingdom",
                    }
                    for d in details
                ]
            }
        raise AssertionError(endpoint)

    out_path = tmp_path / "dedup.jsonl"
    seen_path = tmp_path / "dedup_seen.json"

    res1 = collect_treg_apollo_leads(out_path, seen_path, verticals=["d2c_ecom"], treg_fn=mock_treg)
    assert res1["collected"] == 2
    assert bulk_calls == 1
    assert seen_path.is_file()

    # Run 2: same person IDs are skipped BEFORE paid bulk_enrich!
    bulk_calls = 0
    res2 = collect_treg_apollo_leads(out_path, seen_path, verticals=["d2c_ecom"], treg_fn=mock_treg)
    assert res2["collected"] == 0
    assert res2["people_enriched"] == 0
    assert bulk_calls == 0
    assert _read_jsonl(out_path) == []

    # Run 3: different Apollo person ID, but SAME email returned post-enrich -> still deduped!
    def mock_treg_same_email(endpoint: str, *, method: str = "POST", data: dict[str, Any] | None = None) -> dict[str, Any]:
        if endpoint == ENDPOINT_COMPANIES_SEARCH:
            return mock_treg(endpoint, method=method, data=data)
        if endpoint == ENDPOINT_PEOPLE_SEARCH:
            return {"people": [{"id": "p_new_id_99", "first_name": "Nina", "title": "CEO", "has_email": True}]}
        if endpoint == ENDPOINT_PEOPLE_BULK_ENRICH:
            return {
                "matches": [
                    {
                        "id": "p_new_id_99",
                        "name": "Nina Patel",
                        "title": "CEO",
                        "email": "nina@kinetixwear.com",
                        "linkedin_url": "https://www.linkedin.com/in/nina-patel-new",
                        "country": "United Kingdom",
                    }
                ]
            }
        raise AssertionError(endpoint)

    res3 = collect_treg_apollo_leads(out_path, seen_path, verticals=["d2c_ecom"], treg_fn=mock_treg_same_email)
    assert res3["collected"] == 0


def test_helpers_private_dm_sacred_invariants_and_cli_smoke(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verifies vertical aliases, LPR scoring, bot/channel stripping, Sacred Rules, and CLI smoke."""
    assert resolve_verticals(["d2c", "apps", "gcc", "prop", "ton"]) == list(DEFAULT_VERTICALS)
    assert build_company_search_payload("gcc_mena")["organization_locations"] == [
        "United Arab Emirates",
        "Saudi Arabia",
        "Qatar",
        "Kuwait",
        "Bahrain",
    ]

    # LPR title scoring
    assert score_lpr_title("Founder & CEO")[0] == 3
    assert score_lpr_title("CMO")[0] == 2
    assert score_lpr_title("VP Growth")[0] == 2
    assert score_lpr_title("Performance Marketing")[0] >= 1
    assert score_lpr_title("Former Founder")[0] == 0
    assert score_lpr_title("Executive Assistant to CEO")[0] == 0
    assert score_lpr_title("Software Engineer")[0] == 0

    # Private-DM-Only username sanitization: NEVER *bot or channels
    for bad in (
        "@mybrand_bot",
        "https://t.me/ShopifySupportBot",
        "https://t.me/s/mybrandnews",
        "@fundingtraders_official",
        "@brand_channel",
        "@brand_community",
        "https://t.me/+AbCdEf12345",
        "https://t.me/joinchat/abc",
    ):
        assert sanitize_personal_tg_username(bad) == "", f"Must reject non-personal handle: {bad}"
    assert sanitize_personal_tg_username("@alex_founder") == "alex_founder"
    assert sanitize_personal_tg_username("https://t.me/sarah_growth") == "sarah_growth"

    # CLI --no-paid smoke
    out_cli = tmp_path / "cli_out.jsonl"
    seen_cli = tmp_path / "cli_seen.json"
    rc = cli_main(["--output", str(out_cli), "--seen", str(seen_cli), "--no-paid"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out.strip())
    assert parsed["skipped_budget"] is True
    assert parsed["collected"] == 0

    # Sacred Rules static guard on prod module
    prod_src = Path("leadgen/treg_apollo_vein.py").read_text(encoding="utf-8")
    assert ("creator" + "os") not in prod_src.lower()
    assert "PYTEST_CURRENT_TEST" not in prod_src


def test_real_budget_guard_sqlite_integration_and_apollo_edge_cases(tmp_path: Path) -> None:
    """Tests real SQLite budget_guard integration, _treg.charged_micro, None matches, and email_not_unlocked."""
    import contextlib
    import sqlite3

    from leadgen.budget_guard import (
        check_and_reserve_budget,
        ensure_enrichment_ledger_table,
        get_daily_enrichment_spend,
        record_enrichment_spend,
    )

    cfg = {"enrichment": {"daily_budget_cap_usd": 0.09}}

    def mock_treg_envelope(endpoint: str, *, method: str = "POST", data: dict[str, Any] | None = None) -> dict[str, Any]:
        if endpoint == ENDPOINT_COMPANIES_SEARCH:
            return {
                "_treg": {"http_status": 200, "charged_micro": 26000},
                "result": {
                    "organizations": [
                        {
                            "id": "org_edge_1",
                            "name": "NordicGlow",
                            "primary_domain": "nordicglow.com",
                            "industry": "cosmetics",
                            "country": "Sweden",
                            "technology_names": ["Shopify Plus", "Klaviyo"],
                        },
                        {
                            "id": "org_edge_2",
                            "name": "AuraSleep",
                            "primary_domain": "aurasleep.co",
                            "industry": "health, wellness and fitness",
                            "country": "United States",
                            "technology_names": ["Shopify Plus", "Triple Whale"],
                        },
                    ]
                },
            }
        if endpoint == ENDPOINT_PEOPLE_SEARCH:
            dom = ((data or {}).get("q_organization_domains_list") or [""])[0]
            if dom == "nordicglow.com":
                return {"people": [{"id": "p_e1", "first_name": "Freja", "title": "CEO", "has_email": True}]}
            return {"people": [{"id": "p_e2", "first_name": "Ben", "title": "Founder", "has_email": True}]}
        if endpoint == ENDPOINT_PEOPLE_BULK_ENRICH:
            return {
                "_treg": {"http_status": 200, "charged_micro": 26000},
                "result": {
                    "matches": [
                        {
                            "id": "p_e1",
                            "name": "Freja Lind",
                            "title": "CEO",
                            "email": "email_not_unlocked@domain.com",  # Apollo placeholder must be stripped!
                            "linkedin_url": "https://www.linkedin.com/in/freja-lind",
                            "country": "Sweden",
                        },
                        None,  # Unmatched slot in Apollo bulk_match response
                    ]
                },
            }
        raise AssertionError(endpoint)

    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        ensure_enrichment_ledger_table(conn)

        def guard(provider: str, endpoint: str, est_cost: float) -> bool:
            ok, _reason = check_and_reserve_budget(conn, provider=provider, estimated_cost=est_cost, cfg=cfg)
            return ok

        def record(*, provider: str, endpoint: str, lead_key: str, cost_usd: float, hit: bool) -> None:
            record_enrichment_spend(
                conn,
                provider=provider,
                endpoint=endpoint,
                lead_key=lead_key,
                cost_usd=cost_usd,
                hit=hit,
            )

        out_path = tmp_path / "edge.jsonl"
        seen_path = tmp_path / "edge_seen.json"
        res = collect_treg_apollo_leads(
            out_path,
            seen_path,
            verticals=["d2c_ecom"],
            treg_fn=mock_treg_envelope,
            budget_guard_fn=guard,
            cost_record_fn=record,
        )

        assert res["collected"] == 1
        assert res["people_enriched"] == 1
        assert res["cost_usd"] == 0.052
        assert res["skipped_budget"] is False
        assert get_daily_enrichment_spend(conn, provider="treg") == 0.052

        rows = _read_jsonl(out_path)
        assert len(rows) == 1
        assert rows[0]["email"] == ""  # placeholder stripped cleanly
        assert rows[0]["linkedin_url"] == "https://www.linkedin.com/in/freja-lind"
        assert rows[0]["geo"] == "SE"

        # Next run hits the daily cap at bulk_enrich ($0.052 + $0.026 search + $0.052 est bulk > $0.09) -> graceful skip!
        res2 = collect_treg_apollo_leads(
            tmp_path / "edge2.jsonl",
            seen_path,
            verticals=["d2c_ecom"],
            treg_fn=mock_treg_envelope,
            budget_guard_fn=guard,
            cost_record_fn=record,
        )
        assert res2["skipped_budget"] is True
        assert res2["collected"] == 0
        assert res2["cost_usd"] == 0.026

        # Third run hits the cap before company_search ($0.078 + $0.026 > $0.09) -> $0 spent!
        res3 = collect_treg_apollo_leads(
            tmp_path / "edge3.jsonl",
            seen_path,
            verticals=["d2c_ecom"],
            treg_fn=mock_treg_envelope,
            budget_guard_fn=guard,
            cost_record_fn=record,
        )
        assert res3["skipped_budget"] is True
        assert res3["collected"] == 0
        assert res3["cost_usd"] == 0.0


def test_apollo_paginates_past_page_five_modulo_50(tmp_path: Path) -> None:
    pages_seen: list[int] = []

    def mock_treg(endpoint: str, *, method: str = "POST", data=None, **kwargs):
        if endpoint == ENDPOINT_COMPANIES_SEARCH:
            pages_seen.append(int((data or {}).get("page") or 0))
            return 200, {"organizations": [{"id": f"org_{len(pages_seen)}", "name": "BrandCo", "primary_domain": "brandco.io"}]}, 0.026
        return 200, {"people": [], "matches": []}, 0.0

    for cursor_val, expected_page in ((5, 6), (25, 26), (49, 50), (50, 1)):
        seen_p = tmp_path / f"seen_{cursor_val}.json"
        seen_p.write_text(json.dumps({"seen": {}, "cursor": cursor_val}), encoding="utf-8")
        collect_treg_apollo_leads(
            tmp_path / f"out_{cursor_val}.jsonl",
            seen_p,
            verticals=["d2c_ecom"],
            treg_fn=mock_treg,
        )
        assert pages_seen[-1] == expected_page

