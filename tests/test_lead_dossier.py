#!/usr/bin/env python3
"""Tests for 4-layer lead_dossier enrichment, caching, budget guard & branch selection."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time

from leadgen.lead_dossier import (
    _TregBudgetTracker,
    _clean_ad_brand_query,
    _default_http_fetch,
    _item_matches_lead_brand,
    analyze_site_html,
    build_lead_dossier,
    enrich_leads_with_dossiers,
    fix_utf8_mojibake,
    format_dossier_crm_note,
    select_outreach_branch,
)


def test_layer1_html_extracts_hero_pixels_stores_and_socials() -> None:
    html_body = """
    <html>
      <head>
        <title>CalmPulse AI - Meditation &amp; Sleep</title>
        <meta name="description" content="Guided sleep stories personalized with AI." />
        <script src="https://connect.facebook.net/en_US/fbevents.js"></script>
        <script>fbq('init', '123456'); ttq.load('TT-999'); gtag('config', 'AW-888777');</script>
      </head>
      <body>
        <h1>Sleep deeper in 10 minutes tonight</h1>
        <a href="https://apps.apple.com/us/app/calmpulse/id644123456">iOS App</a>
        <a href="https://play.google.com/store/apps/details?id=com.calmpulse.app">Android</a>
        <a href="https://instagram.com/calmpulseapp">IG</a>
        <a href="https://www.tiktok.com/@calmpulse">TT</a>
        <a href="https://x.com/calmpulse_ai">X</a>
      </body>
    </html>
    """
    res = analyze_site_html(
        "https://calmpulse.ai",
        http_fetch_fn=lambda _u: {"status_code": 200, "url": "https://calmpulse.ai/", "html": html_body},
    )
    assert res["ok"] is True
    assert res["domain"] == "calmpulse.ai"
    assert res["hero_offer"] == "Sleep deeper in 10 minutes tonight"
    assert res["pixels"] == {"meta_pixel": True, "tiktok_pixel": True, "google_ads": True}
    assert res["app_store_url"] == "https://apps.apple.com/us/app/calmpulse/id644123456"
    assert res["play_store_url"] == "https://play.google.com/store/apps/details?id=com.calmpulse.app"
    assert res["social_links"]["instagram_url"] == "https://instagram.com/calmpulseapp"
    assert res["social_links"]["tiktok_url"] == "https://tiktok.com/@calmpulse"
    assert res["social_links"]["x_url"] == "https://x.com/calmpulse_ai"


def test_dossier_branch_selection_and_disk_cache_avoids_repeat_treg(tmp_path: Path) -> None:
    cache_path = tmp_path / "dossier_cache.json"
    http_calls: list[str] = []
    treg_calls: list[str] = []
    store_calls: list[str] = []

    def fake_http(url: str) -> dict:
        http_calls.append(url)
        return {
            "status_code": 200,
            "url": "https://hydrafuel.co/",
            "html": (
                "<html><head><title>HydraFuel</title></head>"
                "<body><h1>Electrolytes with zero sugar</h1>"
                "<script>fbq('init','111');</script>"
                '<a href="https://apps.apple.com/us/app/hydrafuel/id987654">App</a>'
                "</body></html>"
            ),
        }

    def fake_treg(query: str, country: str = "ALL") -> tuple[dict, float]:
        treg_calls.append(f"{query}:{country}")
        return (
            {
                "searchResults": [
                    {
                        "is_active": True,
                        "collation_count": 4,
                        "snapshot": {
                            "page_name": "HydraFuel",
                            "display_format": "VIDEO",
                            "link_url": "https://hydrafuel.co/shop",
                            "body": {"text": "Beat afternoon crash with zero-sugar daily hydration."},
                            "ad_delivery_start_time": "2026-10-01T00:00:00Z",
                            "videos": [{"video_hd_url": "https://cdn.example.com/v.mp4"}],
                        },
                    },
                    {
                        # Unrelated advertiser returned by search must be ignored
                        "is_active": True,
                        "collation_count": 99,
                        "snapshot": {
                            "page_name": "Random Hydra Plumbing",
                            "link_url": "https://randomplumbing.com",
                            "body": {"text": "Plumbing repair today"},
                        },
                    },
                ]
            },
            0.05,
        )

    def fake_store(url: str) -> dict:
        store_calls.append(url)
        return {"app_name": "HydraFuel Tracker", "developer": "HydraFuel Inc", "rating_count": 420}

    lead = {
        "company": "HydraFuel",
        "website": "https://hydrafuel.co",
        "name": "Sam",
    }
    now_ref = datetime(2026, 12, 11, tzinfo=timezone.utc)
    d1 = build_lead_dossier(
        lead,
        cache_path=cache_path,
        allow_treg=True,
        treg_budget_usd=5.0,
        http_fetch_fn=fake_http,
        treg_search_fn=fake_treg,
        store_resolver_fn=fake_store,
        now_utc=now_ref,
    )
    assert d1["branch"] == "A"
    assert d1["pixels"]["meta_pixel"] is True
    assert d1["meta_ads"]["active_ads_count"] == 4
    assert d1["meta_ads"]["video_ads_count"] == 4
    assert d1["meta_ads"]["creative_fatigue_days"] == 71
    assert "Beat afternoon crash" in d1["meta_ads"]["ad_angles"][0]
    assert d1["app_store"]["app_name"] == "HydraFuel Tracker"
    assert d1["app_store"]["rating_count"] == 420
    assert len(http_calls) == 1 and len(treg_calls) == 1 and len(store_calls) == 1

    # Second run hits disk cache completely: 0 extra HTTP / treg / store calls
    d2 = build_lead_dossier(
        lead,
        cache_path=cache_path,
        allow_treg=True,
        treg_budget_usd=5.0,
        http_fetch_fn=fake_http,
        treg_search_fn=fake_treg,
        store_resolver_fn=fake_store,
        now_utc=now_ref,
    )
    assert d2["meta_ads"]["cached"] is True
    assert d2["meta_ads"]["treg_cost_usd"] == 0.0
    assert len(http_calls) == 1 and len(treg_calls) == 1 and len(store_calls) == 1

    note = format_dossier_crm_note(d1)
    assert note.startswith("[SoftUGC v3 Dossier] Ветка A")
    assert "HydraFuel Tracker" in note
    assert "Meta Pixel" in note


def test_treg_budget_cap_stops_additional_calls_and_keeps_layer1_layer3(tmp_path: Path) -> None:
    cache_path = tmp_path / "cap_cache.json"
    treg_queries: list[str] = []

    def fake_http(url: str) -> dict:
        return {
            "status_code": 200,
            "url": url,
            "html": "<html><body><h1>Smart budget app</h1></body></html>",
        }

    def costly_treg(query: str, country: str = "ALL") -> tuple[dict, float]:
        treg_queries.append(query)
        return {"searchResults": []}, 0.45

    leads = [
        {"company": f"Brand{i}", "website": f"https://brand{i}.io"}
        for i in range(6)
    ]
    enriched, stats = enrich_leads_with_dossiers(
        leads,
        cache_path=cache_path,
        max_workers=1,
        max_treg_usd=1.00,
        allow_treg=True,
        http_fetch_fn=fake_http,
        treg_search_fn=costly_treg,
    )
    # 0.45 * 2 = 0.90 <= 1.00; 3rd projected 1.35 > 1.00 -> stops strictly at 2 calls without overshoot
    assert len(treg_queries) == 2
    assert stats["treg_calls_made"] == 2
    assert stats["treg_spent_usd"] <= 1.00
    assert stats["treg_budget_capped"] is True
    assert stats["sites_ok"] == 6
    assert all(item["dossier"]["site"]["hero_offer"] == "Smart budget app" for item in enriched)


def test_select_outreach_branch_priority_A_B_C() -> None:
    assert select_outreach_branch({"meta_ads": {"active_ads_count": 2}, "pixels": {}, "app_store": {"app_name": "X"}}) == "A"
    assert select_outreach_branch({"meta_ads": {"active_ads_count": 0}, "pixels": {"meta_pixel": True}, "app_store": {}}) == "A"
    assert select_outreach_branch({"meta_ads": {"active_ads_count": 0}, "pixels": {"meta_pixel": False}, "app_store": {"app_name": "FitApp", "rating_count": 12}}) == "B"
    assert select_outreach_branch({"meta_ads": {"active_ads_count": 0}, "pixels": {}, "app_store": {}}) == "C"


def test_treg_budget_tracker_clamps_to_hard_cap() -> None:
    assert _TregBudgetTracker(25.0).max_usd == 10.0
    assert _TregBudgetTracker(8.0).max_usd == 8.0
    assert _TregBudgetTracker(-5.0).max_usd == 0.0


def test_cold_start_concurrency_caps_treg_calls(tmp_path: Path) -> None:
    cache_path = tmp_path / "cold_start_cache.json"
    treg_calls: list[str] = []
    lock = threading.Lock()

    def fake_http(url: str) -> dict:
        return {"status_code": 200, "url": url, "html": "<html><body><h1>Product hub</h1></body></html>"}

    def costly_treg(query: str, country: str = "ALL") -> tuple[dict, float]:
        del country
        time.sleep(0.04)
        with lock:
            treg_calls.append(query)
        return {"searchResults": []}, 0.60

    leads = [
        {"company": f"ColdBrand{i}", "website": f"https://coldbrand{i}.io"}
        for i in range(4)
    ]
    _enriched, stats = enrich_leads_with_dossiers(
        leads,
        cache_path=cache_path,
        max_workers=4,
        max_treg_usd=0.50,
        allow_treg=True,
        http_fetch_fn=fake_http,
        treg_search_fn=costly_treg,
    )
    assert len(treg_calls) == 1
    assert stats["treg_calls_made"] == 1
    assert stats["treg_budget_capped"] is True

    # Cheap cold-start run must wake waiting workers and complete all 4 calls within $2.00 cap
    cheap_cache = tmp_path / "cold_start_cheap_cache.json"
    cheap_calls: list[str] = []

    def cheap_treg(query: str, country: str = "ALL") -> tuple[dict, float]:
        del country
        time.sleep(0.02)
        with lock:
            cheap_calls.append(query)
        return {"searchResults": []}, 0.05

    _enriched2, stats2 = enrich_leads_with_dossiers(
        leads,
        cache_path=cheap_cache,
        max_workers=4,
        max_treg_usd=2.00,
        allow_treg=True,
        http_fetch_fn=fake_http,
        treg_search_fn=cheap_treg,
    )
    assert len(cheap_calls) == 4
    assert stats2["treg_calls_made"] == 4
    assert stats2["treg_budget_capped"] is False


def test_concurrent_domain_deduplication(tmp_path: Path) -> None:
    cache_path = tmp_path / "dedupe_cache.json"
    http_calls: list[str] = []
    lock = threading.Lock()

    def slow_http(url: str) -> dict:
        time.sleep(0.05)
        with lock:
            http_calls.append(url)
        return {"status_code": 200, "url": url, "html": "<html><body><h1>Shared SaaS Hero</h1></body></html>"}

    leads = [
        {"company": "SharedSaaS", "website": "https://sharedfit.io"},
        {"company": "SharedSaaS Clone", "website": "https://sharedfit.io"},
    ]
    enriched, stats = enrich_leads_with_dossiers(
        leads,
        cache_path=cache_path,
        max_workers=4,
        max_treg_usd=0.0,
        allow_treg=False,
        http_fetch_fn=slow_http,
    )
    assert stats["sites_ok"] == 2
    assert len(http_calls) == 1
    assert all(item["dossier"]["site"]["hero_offer"] == "Shared SaaS Hero" for item in enriched)


def test_fix_utf8_mojibake_and_http_fetch_decode_cyrillic_without_charset_header(monkeypatch) -> None:
    orig = "Меньше хаоса. Больше ясности. ТОЧЁНО."
    mojibake = orig.encode("utf-8").decode("latin-1")
    assert fix_utf8_mojibake(mojibake) == orig
    assert fix_utf8_mojibake("Eléonore — Paris") == "Eléonore — Paris"
    assert fix_utf8_mojibake("ПИНКМАН") == "ПИНКМАН"

    utf8_html = f"<html><head><title>{orig}</title></head><body><h1>{orig}</h1></body></html>".encode("utf-8")

    class FakeResp:
        status_code = 200
        url = "https://tocheno.ru"
        headers = {"Content-Type": "text/html"}  # No charset -> requests falls back to ISO-8859-1
        encoding = "ISO-8859-1"
        apparent_encoding = "utf-8"

        def iter_content(self, chunk_size: int = 16384):
            yield utf8_html

    class FakeSess:
        def get(self, *args, **kwargs):
            return FakeResp()

        def close(self) -> None:
            pass

    monkeypatch.setattr("requests.Session", FakeSess)
    res = _default_http_fetch("https://tocheno.ru")
    assert orig in res["html"]
    parsed = analyze_site_html("https://tocheno.ru", http_fetch_fn=lambda _u: res)
    assert parsed["title"] == orig

    # Cached string where prior whitespace normalization turned '\x85' in 'Ñ\x85' into space
    damaged = "Ð\x9cÐµÐ½Ñ\x8cÑ\x88Ðµ Ñ Ð°Ð¾Ñ\x81Ð°. Ð\x91Ð¾Ð»Ñ\x8cÑ\x88Ðµ Ñ\x8fÑ\x81Ð½Ð¾Ñ\x81Ñ\x82Ð¸. Ð¢Ð\x9eÐ§Ã\x8bÐ\x9dÐ\x9e."
    fixed = fix_utf8_mojibake(damaged)
    assert "Меньше хаоса. Больше ясности." in fixed
    assert "Ð" not in fixed and "Ñ" not in fixed


def test_meta_ad_query_and_matcher_reject_scheduling_domains_and_person_namesakes() -> None:
    # Scheduling / link-in-bio domains never get queried as advertiser brands
    assert _clean_ad_brand_query({"name": "Artem Shtanov", "company": "zcal"}, "zcal.co") == ""
    assert _clean_ad_brand_query({"name": "Alice", "company": "Calendly"}, "calendly.com") == ""
    assert _clean_ad_brand_query({"name": "Павел", "company": "Павел"}, "tenchat.ru") == ""

    # Personal names fall back to real company domain, or empty when no website exists
    assert _clean_ad_brand_query({"name": "Roman Medvedev", "company": "Roman Medvedev"}, "appstorespy.com") == "appstorespy.com"
    assert _clean_ad_brand_query({"name": "Vadim", "company": "Vadim"}, "upwms.com") == "upwms.com"
    assert _clean_ad_brand_query({"name": "Roman Medvedev", "company": "Roman Medvedev"}, "") == ""

    # Founder-eponymous brands with matching domain stay intact
    assert _clean_ad_brand_query({"name": "Youmi Beauty", "company": "YOUMI BEAUTY"}, "youmibeauty.com") == "YOUMI BEAUTY"

    # Ad pointing to unrelated commercial domain must NOT match by person page_name or scheduling host
    assert (
        _item_matches_lead_brand(
            {},
            {"page_name": "Vadim", "link_url": "https://impermeabilizar.es/promo"},
            target_domain="upwms.com",
            target_brand="Vadim",
        )
        is False
    )
    assert (
        _item_matches_lead_brand(
            {},
            {"page_name": "zcal", "link_url": "https://happyskin.com/eczema?cal=zcal.co"},
            target_domain="zcal.co",
            target_brand="zcal",
        )
        is False
    )
