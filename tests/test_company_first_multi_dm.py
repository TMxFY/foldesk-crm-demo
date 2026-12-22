from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any

from leadgen import freshness_gate as fg
from leadgen import lead_helpers as lh
from leadgen import multi_dm_waterfall as mdm
from leadgen import online_activity as oa
from leadgen import sync_manual_outreach_sheet as smos
from leadgen import treg_client

NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)


def _iso_days_ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def _epoch_days_ago(days: float) -> int:
    return int((NOW - timedelta(days=days)).timestamp())


def test_freshness_gate_shopify_pixels_meta_ads_and_organic_gap() -> None:
    html = """
    <html>
      <head>
        <script>
          window.TriplePixelData = {};
          fbq('init', '1234567890123456');
          fbq('init', '987654321098765');
          ttq.load('C12345');
        </script>
        <script src="https://cdn.shopify.com/s/files/theme.js"></script>
        <script src="https://static.klaviyo.com/onsite/js/klaviyo.js"></script>
        <script src="https://cdn.rechargeapps.com/widget.js"></script>
      </head>
      <body>
        <a href="https://tiktok.com/@lumiskinbrand">TikTok</a>
      </body>
    </html>
    """
    products_json = json.dumps(
        {
            "products": [
                {"id": 1, "variants": [{"price": "40.00"}]},
                {"id": 2, "variants": [{"price": "68.00"}]},
                {"id": 3, "variants": [{"price": "80.00"}]},
            ]
        }
    )

    def fake_http(url: str) -> tuple[int, str]:
        if url == "https://lumiskin.com":
            return 200, html
        if url == "https://lumiskin.com/products.json?limit=5":
            return 200, products_json
        return 404, ""

    called_eps: list[str] = []

    def fake_treg(endpoint: str, method: str = "POST", data: dict[str, Any] | None = None, **kw: Any):
        called_eps.append(endpoint)
        if endpoint == "treg.meta-ads.library.advertiser":
            return (
                200,
                {
                    "output": {
                        "ads": [
                            {"id": "a1", "is_active": True, "countries": ["US"], "start_date": _iso_days_ago(5)},
                            {"id": "a2", "is_active": True, "countries": ["US"], "start_date": _iso_days_ago(32)},
                            {"id": "a3", "is_active": False, "countries": ["US"], "start_date": _iso_days_ago(1)},
                        ]
                    }
                },
                0.00165,
            )
        return 404, None, 0.0

    def fake_social(platform: str, handle: str) -> dict[str, Any]:
        assert platform == "tiktok"
        assert handle == "lumiskinbrand"
        return {
            "videos": [
                {"playCount": 1200, "createTime": _epoch_days_ago(20)},
                {"playCount": 1800, "createTime": _epoch_days_ago(35)},
                {"playCount": 900, "createTime": _epoch_days_ago(50)},
            ]
        }

    res = fg.check_company_freshness(
        "LumiSkin",
        "https://www.lumiskin.com",
        treg_fn=fake_treg,
        http_get_fn=fake_http,
        social_fn=fake_social,
        now=NOW,
    )

    assert res["passed"] is True
    assert res["aov_est"] == 68.0
    assert res["pixel_ids"] == ["1234567890123456", "987654321098765"]
    assert res["active_ads_count"] == 2
    assert res["newest_ad_age_days"] == 5.0
    assert res["oldest_ad_age_days"] == 32.0
    assert any("creative_fatigue_hook" in r for r in res["freshness_reasons"])
    assert "pixel:triplewhale" in res["budget_proof"]
    assert "pixel:meta_pixel" in res["budget_proof"]
    assert "pixel:klaviyo" in res["budget_proof"]
    assert "pixel:recharge" in res["budget_proof"]
    assert "pixel:tiktok_pixel" in res["budget_proof"]
    assert res["signals"]["is_shopify"] is True
    assert res["signals"]["shopify_products_count"] == 3
    assert res["organic_gap"]["has_gap"] is True
    assert res["organic_gap"]["median_views"] == 1200
    assert res["organic_gap"]["last_post_age_days"] == 20.0
    assert "lumiskinbrand" in res["organic_gap"]["organic_gap_note"]
    assert called_eps == ["treg.meta-ads.library.advertiser"]
    assert res["cost_usd"] == 0.00165


def test_freshness_gate_app_store_30d_reviews_and_parked_fail() -> None:
    lookup = json.dumps(
        {
            "results": [
                {
                    "trackName": "FitTrack AI",
                    "sellerUrl": "https://fittrack.app",
                    "userRatingCount": 420,
                    "averageUserRating": 4.7,
                    "currentVersionReleaseDate": _iso_days_ago(10),
                }
            ]
        }
    )
    rss = json.dumps(
        {
            "feed": {
                "entry": [
                    {"im:rating": {"label": "5"}, "updated": {"label": _iso_days_ago(4)}},
                    {"im:rating": {"label": "4"}, "updated": {"label": _iso_days_ago(25)}},
                    {"im:rating": {"label": "3"}, "updated": {"label": _iso_days_ago(45)}},
                ]
            }
        }
    )

    def fake_http_app(url: str) -> tuple[int, str]:
        if "itunes.apple.com/lookup" in url:
            return 200, lookup
        if "customerreviews" in url:
            return 200, rss
        if url == "https://fittrack.app":
            return 200, "<html><script>revenuecat; superwall;</script></html>"
        return 404, ""

    app_res = fg.check_company_freshness(
        "FitTrack AI",
        "fittrack.app",
        app_id="https://apps.apple.com/us/app/fittrack/id1234567890",
        http_get_fn=fake_http_app,
        check_meta_ads=False,
        check_social_gap=False,
        now=NOW,
    )
    assert app_res["passed"] is True
    assert app_res["app_reviews_30d"] == 2
    assert app_res["app_last_release_days"] == 10.0
    assert "pixel:revenuecat" in app_res["budget_proof"]
    assert "pixel:superwall" in app_res["budget_proof"]
    assert "app_store:2_reviews_30d" in app_res["budget_proof"]

    parked_res = fg.check_company_freshness(
        "DeadBrand",
        "deadbrand.com",
        http_get_fn=lambda url: (200, "<html><title>Domain Parked</title>Buy this domain at GoDaddy</html>"),
        check_meta_ads=True,
        check_social_gap=False,
        treg_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Must not call paid meta ads on parked domain")),
        now=NOW,
    )
    assert parked_res["passed"] is False
    assert "parked_domain" in parked_res["fail_reasons"]


def test_freshness_gate_stale_ads_rejected_when_no_other_signal() -> None:
    def fake_treg(endpoint: str, **kw: Any):
        if endpoint == "treg.meta-ads.library.advertiser":
            return (
                200,
                {"ads": [{"id": "old1", "is_active": True, "countries": ["US"], "start_date": _iso_days_ago(60)}]},
                0.0012,
            )
        return 404, None, 0.0

    res = fg.check_company_freshness(
        "OldAds Co",
        "oldads.co",
        http_get_fn=lambda url: (200, "<html><body>plain static brochure</body></html>") if url == "https://oldads.co" else (404, ""),
        treg_fn=fake_treg,
        check_social_gap=False,
        now=NOW,
    )
    assert res["passed"] is False
    assert res["active_ads_count"] == 1
    assert "stale_meta_ads_over_30d" in res["fail_reasons"]


def test_multi_dm_waterfall_role_diverse_catchall_bb_and_5step_wa() -> None:
    calls: list[tuple[str, Any]] = []

    def fake_treg(endpoint: str, method: str = "POST", data: dict[str, Any] | None = None, query: dict[str, str] | None = None, **kw: Any):
        calls.append((endpoint, data or query))
        if endpoint == "apollo.people.search":
            return (
                200,
                {
                    "people": [
                        {
                            "id": "ap1",
                            "first_name": "Elena",
                            "last_name": "Vance",
                            "title": "Co-Founder & CEO",
                            "linkedin_url": "https://www.linkedin.com/in/elena-vance",
                            "organization": {"estimated_num_employees": 35, "linkedin_url": "https://www.linkedin.com/company/lumiskin"},
                        }
                    ]
                },
                0.0,
            )
        if endpoint == "blitzapi.people.waterfall-icp":
            return (
                200,
                {
                    "results": [
                        {
                            "first_name": "Marcus",
                            "last_name": "Cole",
                            "full_name": "Marcus Cole",
                            "headline": "Head of Growth",
                            "linkedin_url": "https://www.linkedin.com/in/marcus-cole",
                        },
                        {
                            "first_name": "Sarah",
                            "last_name": "Lin",
                            "full_name": "Sarah Lin",
                            "headline": "Creative Strategist",
                            "linkedin_url": "https://www.linkedin.com/in/sarah-lin",
                        },
                    ]
                },
                0.002,
            )
        if endpoint == "blitzapi.people.email.find":
            li = (data or {}).get("person_linkedin_url", "")
            if "elena-vance" in li:
                return 200, {"found": True, "email": "elena@lumiskin.com"}, 0.001
            if "marcus-cole" in li:
                return 200, {"found": True, "email": "marcus@lumiskin.com"}, 0.001
            return 200, {"found": False}, 0.0
        if endpoint == "findymail.search.name":
            return 200, {"contact": {"email": "sarah@lumiskin.com"}}, 0.0198
        if endpoint == "millionverifier.people.email.verify":
            em = (query or {}).get("email")
            if em == "elena@lumiskin.com":
                return 200, {"result": "ok"}, 0.00178
            if em == "marcus@lumiskin.com":
                return 200, {"result": "catch_all"}, 0.00178
            return 200, {"result": "invalid"}, 0.00178
        if endpoint == "bounceban.people.email.verify.waterfall":
            em = (query or {}).get("email")
            assert em == "marcus@lumiskin.com", f"BounceBan MUST only run on catch_all/unknown, got {em}"
            return 200, {"result": "deliverable", "score": 96}, 0.004
        if endpoint == "blitzapi.people.phone.find":
            li = (data or {}).get("person_linkedin_url", "")
            if "elena-vance" in li:
                return 200, {"found": True, "phone": "+14155550123"}, 0.001
            if "marcus-cole" in li:
                return 200, {"found": True, "phone": "+14155550199"}, 0.001
            return 200, {"found": True, "phone": "+18005551234"}, 0.001
        if endpoint == "hlrlookup.people.phone.validate":
            num = (data or {}).get("telephone_number")
            assert num != "18005551234", "Toll-free must be rejected before HLR lookup"
            if num == "14155550123":
                return 200, {"results": [{"error": "NONE", "telephone_number_type": "MOBILE", "original_network_details": {"name": "AT&T"}}]}, 0.0
            if num == "14155550199":
                return 200, {"results": [{"error": "NONE", "telephone_number_type": "LANDLINE", "original_network_details": {"name": "BT"}}]}, 0.0
        return 404, None, 0.0

    # Inject a footer support wa.me button to prove it is NEVER scraped into LPR contacts
    dms = mdm.find_company_decision_makers(
        "LumiSkin",
        "lumiskin.com",
        min_dms=2,
        max_dms=3,
        phone_first=False,
        allow_apollo_bulk_enrich=True,
        discover_socials=False,
        site_contacts={"whatsapp": "https://wa.me/18889990000", "phone": "+18889990000", "founder_x": "https://x.com/elenavance"},
        treg_fn=fake_treg,
        wa_probe_fn=None,  # No live probe -> MUST NOT fake is_on_whatsapp=True!
    )

    assert len(dms) == 3
    dm1, dm2, dm3 = dms
    assert dm1["dm_slot"] == "dm1" and dm1["role_class"] == "economic_buyer"
    assert dm2["dm_slot"] == "dm2" and dm2["role_class"] == "operational_champion"
    assert dm3["dm_slot"] == "dm3" and dm3["role_class"] == "operational_champion"

    assert dm1["contacts"]["email_verif_status"] == "valid"
    assert dm2["contacts"]["email_verif_status"] == "catchall_verified_bb"
    assert dm3["contacts"]["email_verif_status"] == "invalid"

    # BounceBan called EXACTLY once (only on Marcus catch_all!)
    bb_calls = [c for c in calls if c[0] == "bounceban.people.email.verify.waterfall"]
    assert len(bb_calls) == 1

    # DM1 mobile verified via HLR, NOT probed -> NEVER faked as is_on_whatsapp=True!
    assert dm1["contacts"]["phone_e164"] == "+14155550123"
    assert dm1["contacts"]["whatsapp_verif"]["is_mobile"] is True
    assert dm1["contacts"]["whatsapp_verif"]["is_on_whatsapp"] is None
    assert dm1["contacts"]["whatsapp_verif"]["wa_usable"] is False
    assert dm1["contacts"]["whatsapp_verif"]["wa_check_status"] == "requires_vps_whatsmeow"

    # DM2 landline rejected
    assert dm2["contacts"]["phone_e164"] == ""
    assert dm2["contacts"]["whatsapp_url"] == ""
    assert dm2["contacts"]["whatsapp_verif"]["is_mobile"] is False
    assert dm2["contacts"]["whatsapp_verif"]["wa_check_status"] == "rejected_landline"

    # DM3 toll-free rejected before HLR
    assert dm3["contacts"]["phone_e164"] == ""
    assert dm3["contacts"]["whatsapp_verif"]["is_support_rejected"] is True
    assert dm3["contacts"]["whatsapp_verif"]["wa_check_status"] == "rejected_toll_free"

    # Never leaked footer support phone
    assert all("8889990000" not in str(d["contacts"]) for d in dms)


def test_multi_dm_waterfall_voip_rejected_and_wa_probe_live_and_serper_fallback() -> None:
    def fake_treg(endpoint: str, data: dict[str, Any] | None = None, query: dict[str, str] | None = None, **kw: Any):
        if endpoint == "apollo.people.search":
            return 200, {"people": []}, 0.0
        if endpoint == "serper.web.search":
            return (
                200,
                {
                    "organic": [
                        {
                            "title": "Maya Patel - Founder & CEO at GlowApp | LinkedIn",
                            "link": "https://www.linkedin.com/in/maya-patel",
                            "snippet": "Building GlowApp",
                        },
                        {
                            "title": "Noah Kim - VP Marketing at GlowApp | LinkedIn",
                            "link": "https://www.linkedin.com/in/noah-kim",
                            "snippet": "Growth & paid social",
                        },
                    ]
                },
                0.001,
            )
        if endpoint == "blitzapi.people.phone.find":
            if "maya-patel" in (data or {}).get("person_linkedin_url", ""):
                return 200, {"found": True, "phone": "+447540822872"}, 0.001
            return 200, {"found": True, "phone": "+14155550177"}, 0.001
        if endpoint == "hlrlookup.people.phone.validate":
            if (data or {}).get("telephone_number") == "447540822872":
                return 200, {"results": [{"error": "NONE", "telephone_number_type": "MOBILE", "original_network_details": {"name": "Telefonica UK"}}]}, 0.0
            return 200, {"results": [{"error": "NONE", "telephone_number_type": "VOIP", "original_network_details": {"name": "Twilio"}}]}, 0.0
        return 404, None, 0.0

    dms = mdm.find_company_decision_makers(
        "GlowApp",
        "glowapp.io",
        min_dms=2,
        max_dms=2,
        verify_emails=False,
        treg_fn=fake_treg,
        wa_probe_fn=lambda phone: {"is_on_whatsapp": True, "status": "verified_on_whatsapp"},
    )
    assert len(dms) == 2
    assert dms[0]["source"] == "serper_xray"
    assert dms[0]["contacts"]["whatsapp_verif"]["is_on_whatsapp"] is True
    assert dms[0]["contacts"]["whatsapp_verif"]["wa_usable"] is True
    assert dms[0]["contacts"]["whatsapp_url"] == "https://wa.me/447540822872"
    assert dms[1]["contacts"]["phone_e164"] == ""
    assert dms[1]["contacts"]["whatsapp_verif"]["wa_check_status"] == "rejected_voip"


def test_us_wireless_mobile_or_landline_and_filtrat_catchall_and_domain_guard() -> None:
    calls: list[str] = []

    def fake_treg(endpoint: str, data: dict[str, Any] | None = None, query: dict[str, str] | None = None, **kw: Any):
        calls.append(endpoint)
        if endpoint == "apollo.people.search":
            return (
                200,
                {
                    "people": [
                        {"id": "1", "name": "Alice Wong", "title": "CEO", "linkedin_url": "https://www.linkedin.com/in/alice-wong"},
                        {"id": "2", "name": "Bob Reed", "title": "CMO", "linkedin_url": "https://www.linkedin.com/in/bob-reed"},
                    ]
                },
                0.0,
            )
        if endpoint == "blitzapi.people.email.find":
            if "alice" in (data or {}).get("person_linkedin_url", ""):
                return 200, {"found": True, "email": "alice@wrongothercompany.com"}, 0.001
            return 200, {"found": True, "email": "bob@petglow.com"}, 0.001
        if endpoint == "treg.people.email.find":
            return 200, {"output": {"email": "alice@petglow.com"}}, 0.001
        if endpoint == "millionverifier.people.email.verify":
            return 200, {"result": "catch_all"}, 0.00178
        if endpoint == "filtrat.people.email.verify.resolve_catchall":
            return 200, {"status": "verified", "catchall_resolved": True}, 0.0009
        if endpoint == "blitzapi.people.phone.find":
            if "alice" in (data or {}).get("person_linkedin_url", ""):
                return 200, {"found": True, "phone": "+13105550111"}, 0.001
            return 200, {"found": True, "phone": "+13105550122"}, 0.001
        if endpoint == "hlrlookup.people.phone.validate":
            num = (data or {}).get("telephone_number")
            if num == "13105550111":
                return 200, {"results": [{"error": "NONE", "telephone_number_type": "MOBILE_OR_LANDLINE", "original_network_details": {"name": "VERIZON WIRELESS-CA"}}]}, 0.0
            return 200, {"results": [{"error": "NONE", "telephone_number_type": "MOBILE_OR_LANDLINE", "original_network_details": {"name": "COMCAST IP PHONE"}}]}, 0.0
        return 404, None, 0.0

    dms = mdm.find_company_decision_makers(
        "PetGlow",
        "try.petglow.com",
        min_dms=2,
        max_dms=2,
        phone_first=False,
        verify_emails=True,
        discover_socials=False,
        treg_fn=fake_treg,
    )
    assert len(dms) == 2
    assert dms[0]["contacts"]["email"] == "alice@petglow.com"  # rejected off-domain, recovered via treg.people.email.find!
    assert dms[0]["contacts"]["email_verif_status"] == "catchall_verified"
    assert dms[0]["contacts"]["whatsapp_verif"]["is_mobile"] is True
    assert dms[0]["contacts"]["whatsapp_verif"]["carrier_type"] == "MOBILE_WIRELESS"
    assert dms[0]["contacts"]["whatsapp_verif"]["wa_usable"] is False  # never faked without live whatsmeow probe!
    assert dms[1]["contacts"]["whatsapp_verif"]["is_mobile"] is False  # Comcast wireline/VoIP rejected!
    assert "filtrat.people.email.verify.resolve_catchall" in calls
    assert "treg.people.email.find" in calls
    assert "apollo.people.bulk_enrich" not in calls

    act = oa.check_dm_online_activity(dms[0], treg_fn=lambda *a, **k: (404, None, 0.0), allow_paid=False)
    assert act["email_verified"] is True
    assert act["online_tier"] == act["tier"] == "ACTIVE"
    assert act["online_score"] == 45  # +30 catchall_verified + +15 HLR mobile!


def test_online_activity_scoring_tiers_and_best_channel() -> None:
    paid_calls: list[str] = []

    def fake_treg(endpoint: str, **kw: Any):
        paid_calls.append(endpoint)
        if endpoint == "treg.linkedin.user.posts":
            return 200, {"output": {"posts": [{"postedAt": _iso_days_ago(3)}]}}, 0.00099
        if endpoint == "anyapi.x.search.posts":
            return 200, {"output": {"data": {"items": [{"createdUtc": _epoch_days_ago(20)}]}}}, 0.00039
        return 404, None, 0.0

    def fake_monid(platform: str, handle: str):
        if platform == "x":
            return {"posts": [{"createdUtc": _epoch_days_ago(5)}]}
        if platform == "instagram":
            return {"reels": [{"taken_at": _epoch_days_ago(10)}]}
        return None

    hot = oa.check_dm_online_activity(
        {
            "contacts": {
                "email": "elena@lumiskin.com",
                "email_verif_status": "catchall_verified_bb",
                "linkedin": "https://www.linkedin.com/in/elena-vance",
                "x": "https://x.com/elenavance",
                "ig": "https://instagram.com/elenavance",
                "tg": "elenavance",
                "whatsapp_verif": {"is_mobile": True, "is_support_rejected": False, "wa_usable": True},
            }
        },
        treg_fn=fake_treg,
        monid_fn=fake_monid,
        tg_status_fn=lambda u: {"status": "recently", "premium": True},
        now=NOW,
    )
    assert hot["online_score"] == 100
    assert hot["tier"] == "HOT_ACTIVE"
    assert hot["best_channel"] == "telegram"
    # X hit free monid first -> must NOT call paid anyapi.x.search.posts!
    assert "anyapi.x.search.posts" not in paid_calls
    assert paid_calls == ["treg.linkedin.user.posts"]

    active = oa.check_dm_online_activity(
        {
            "contacts": {
                "email": "m@brand.com",
                "email_verif_status": "valid",
                "whatsapp_verif": {"is_mobile": True, "is_support_rejected": False},
            }
        },
        allow_paid=False,
        now=NOW,
    )
    assert active["online_score"] == 45
    assert active["tier"] == "ACTIVE"
    assert active["best_channel"] == "phone_call"

    ghost = oa.check_dm_online_activity(
        {
            "contacts": {
                "email": "bad@brand.com",
                "email_verif_status": "invalid",
                "linkedin": "https://www.linkedin.com/in/ghost-person",
                "x": "https://x.com/ghostx",
            }
        },
        treg_fn=lambda ep, **kw: (
            (200, {"posts": [{"postedAt": _iso_days_ago(95)}]}, 0.00099)
            if ep == "treg.linkedin.user.posts"
            else (200, {"data": {"items": [{"createdUtc": _epoch_days_ago(120)}]}}, 0.00039)
        ),
        monid_fn=lambda p, h: None,
        now=NOW,
    )
    assert ghost["online_score"] == 0
    assert ghost["tier"] == "GHOST_REJECT"
    assert ghost["best_channel"] == ""


def test_check_social_freshness_real_and_wired_stubs(monkeypatch: Any) -> None:
    fresh = oa.check_social_freshness_real(
        "x",
        "@freshfounder",
        max_age_days=60,
        fetcher_fn=lambda p, h: {"posts": [{"createdUtc": _epoch_days_ago(7)}]},
        now=NOW,
    )
    assert fresh["status"] == "fresh" and fresh["fresh"] is True and fresh["last_post_age_days"] == 7.0

    stale = oa.check_social_freshness_real(
        "instagram",
        "oldbrand",
        max_age_days=60,
        fetcher_fn=lambda p, h: None,
        profile_fetcher_fn=lambda h: {"latestPosts": [{"timestamp": _iso_days_ago(90)}]},
        now=NOW,
    )
    assert stale["status"] == "stale_post" and stale["fresh"] is False

    empty = oa.check_social_freshness_real(
        "x",
        "emptyacct",
        fetcher_fn=lambda p, h: {"posts": []},
        now=NOW,
    )
    assert empty["status"] == "no_posts" and empty["fresh"] is False

    # Stub delegation in sync_manual_outreach_sheet
    assert smos.check_social_freshness("x", "no_fetcher") == {"status": "unknown", "last_post_age_days": None}
    delegated = smos.check_social_freshness(
        "x",
        "fresh_via_sync",
        max_age_days=60,
        fetcher_fn=lambda p, h: {"posts": [{"createdUtc": _epoch_days_ago(4)}]},
        now=NOW,
    )
    assert delegated["status"] == "fresh" and delegated["last_post_age_days"] == 4.0

    # GOOD must NOT include memecoin/token
    assert "Токен / мемкоин" not in lh.GOOD

    # Wired find_company_decision_maker stub respects TREG_ENRICH & check_treg_ready
    monkeypatch.setenv("TREG_ENRICH", "0")
    assert lh.find_company_decision_maker("Brand", "brand.com") == {}

    monkeypatch.setenv("TREG_ENRICH", "1")
    monkeypatch.setattr(treg_client, "check_treg_ready", lambda: False)
    assert lh.find_company_decision_maker("Brand", "brand.com") == {}

    monkeypatch.setattr(treg_client, "check_treg_ready", lambda: True)
    monkeypatch.setattr(
        mdm,
        "find_company_decision_makers",
        lambda company, domain="", min_dms=2, **kw: [
            {
                "dm_slot": "dm1",
                "name": "Elena Vance",
                "role": "Founder",
                "contacts": {
                    "email": "elena@brand.com",
                    "email_verif_status": "valid",
                    "linkedin": "https://www.linkedin.com/in/elena-vance",
                    "x": "https://x.com/elenavance",
                    "tg": "elenavance",
                    "phone_e164": "+14155550123",
                    "whatsapp_url": "https://wa.me/14155550123",
                },
            },
            {"dm_slot": "dm2", "name": "Marcus Cole", "role": "Head of Growth", "contacts": {}},
        ],
    )
    res_dm = lh.find_company_decision_maker("Brand", "brand.com")
    assert res_dm["founder_name"] == "Elena Vance"
    assert res_dm["work_email"] == "elena@brand.com"
    assert res_dm["founder_linkedin"] == "https://www.linkedin.com/in/elena-vance"
    assert res_dm["username"] == "elenavance"
    assert len(res_dm["decision_makers"]) == 2
