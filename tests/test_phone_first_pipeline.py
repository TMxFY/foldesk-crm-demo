from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

import pytest

from leadgen import budget_guard, multi_dm_waterfall as mdm, online_activity as oa, tg_phone_probe


def test_phone_first_skips_apollo_and_paid_emails_and_caps_phone_router() -> None:
    calls: list[tuple[str, dict[str, Any] | None, dict[str, str] | None]] = []

    def fake_treg(
        endpoint: str,
        *,
        method: str | None = None,
        data: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ):
        calls.append((endpoint, data, headers))
        if endpoint == "apollo.people.search":
            return (
                200,
                {
                    "people": [
                        {
                            "id": "p1",
                            "name": "Maya Patel",
                            "first_name": "Maya",
                            "last_name": "Patel",
                            "title": "Founder & CEO",
                            "linkedin_url": "https://www.linkedin.com/in/maya-patel",
                        },
                        {
                            "id": "p2",
                            "name": "Liam Chen",
                            "first_name": "Liam",
                            "last_name": "Chen",
                            "title": "Head of Growth",
                            "linkedin_url": "https://www.linkedin.com/in/liam-chen",
                        },
                    ]
                },
                0.0,
            )
        if endpoint == "treg.people.phone.find":
            assert headers is not None and "X-Treg-Route-Max-Cost" in headers
            assert float(headers["X-Treg-Route-Max-Cost"]) <= 0.015 + 1e-9
            assert data and all(str(v).strip() for v in data.values()), f"No empty fields allowed: {data}"
            if "maya-patel" in data.get("linkedin_url", ""):
                return 200, {"output": {"phone": "+14155550111"}}, 0.0048
            return 200, {"output": {"phone": "+14155550222"}}, 0.0048
        if endpoint == "hlrlookup.people.phone.validate":
            return (
                200,
                {
                    "results": [
                        {
                            "error": "NONE",
                            "telephone_number_type": "MOBILE_OR_LANDLINE",
                            "original_network_details": {"name": "PACIFIC BELL"},
                        }
                    ]
                },
                0.0,
            )
        if endpoint == "hlrlookup.people.phone.network":
            assert data and data["save_to_cache"] == "PRIVATE" and data["cache_days_global"] == 0
            num = data["telephone_number"]
            if num == "14155550111":
                return (
                    200,
                    {
                        "results": [
                            {
                                "error": "NONE",
                                "is_ported": True,
                                "current_network_details": {"name": "T-MOBILE USA INC."},
                            }
                        ]
                    },
                    0.003304,
                )
            return (
                200,
                {
                    "results": [
                        {
                            "error": "NONE",
                            "is_ported": True,
                            "current_network_details": {"name": "COMCAST IP PHONE"},
                        }
                    ]
                },
                0.003304,
            )
        if endpoint == "serper.web.search":
            q = (data or {}).get("q", "")
            if "Maya Patel" in q:
                return (
                    200,
                    {
                        "organic": [
                            {"link": "https://x.com/mayapatel/status/123456"},  # ignored (tweet URL)
                            {"link": "https://x.com/mayapatel"},
                            {"link": "https://www.instagram.com/reel/ABC123/"},  # ignored (reel URL)
                            {"link": "https://www.instagram.com/mayabuilds/"},
                        ]
                    },
                    0.001,
                )
            return 200, {"organic": []}, 0.001
        raise AssertionError(f"Unexpected endpoint called in phone_first mode: {endpoint}")

    tg_hits = {
        "+14155550111": {
            "found": True,
            "tg_username": "maya_patel",
            "tg_id": 987654321,
            "tg_first_name": "Maya",
            "tg_last_name": "Patel",
            "tg_last_seen_bucket": "recently",
            "is_active_14d": True,
            "is_premium": True,
            "status": "found_with_username",
        }
    }
    dms = mdm.find_company_decision_makers(
        "GlowPet",
        "glowpet.com",
        min_dms=2,
        max_dms=2,
        phone_first=True,
        budget_cap_usd=0.10,
        treg_fn=fake_treg,
        tg_probe_fn=lambda phones: {p: tg_hits[p] for p in phones if p in tg_hits},
    )

    called_names = [c[0] for c in calls]
    for banned in (
        "apollo.people.bulk_enrich",
        "blitzapi.people.email.find",
        "treg.people.email.find",
        "findymail.search.name",
        "millionverifier.people.email.verify",
        "filtrat.people.email.verify.resolve_catchall",
        "bounceban.people.email.verify.waterfall",
    ):
        assert banned not in called_names, f"{banned} must be skipped in phone_first=True"

    assert len(dms) == 2
    dm1, dm2 = dms

    # DM1 ported US number resolved via MNP -> MOBILE_WIRELESS, never faked as on WhatsApp!
    assert dm1["contacts"]["phone_e164"] == "+14155550111"
    wv1 = dm1["contacts"]["whatsapp_verif"]
    assert wv1["is_mobile"] is True
    assert wv1["carrier_type"] == "MOBILE_WIRELESS"
    assert wv1["current_carrier_name"] == "T-MOBILE USA INC."
    assert wv1["is_ported"] is True
    assert wv1["hlr_mnp_checked"] is True
    assert wv1["wa_usable"] is False
    assert wv1["is_on_whatsapp"] is None
    assert wv1["wa_check_status"] == "requires_vps_whatsmeow"

    # Founder IG/X + Telegram reverse-probe attached cleanly
    assert dm1["contacts"]["x"] == "https://x.com/mayapatel"
    assert dm1["contacts"]["ig"] == "https://instagram.com/mayabuilds"
    assert dm1["contacts"]["tg"] == "@maya_patel"
    assert dm1["contacts"]["tg_probe"]["is_premium"] is True

    # DM2 ported to Comcast IP Phone (VoIP/wireline) -> rejected!
    assert dm2["contacts"]["phone_e164"] == ""
    assert dm2["contacts"]["whatsapp_verif"]["is_mobile"] is False
    assert dm2["contacts"]["whatsapp_verif"]["current_carrier_name"] == "COMCAST IP PHONE"
    assert dm2["contacts"]["whatsapp_verif"]["hlr_mnp_checked"] is True

    # Best channel prefers phone_call when HLR mobile verified and no fresher social timestamps exist
    act = oa.check_dm_online_activity(dm1, treg_fn=lambda *a, **k: (404, None, 0.0), allow_paid=False)
    assert act["hlr_mobile"] is True
    assert act["best_channel"] == "phone_call"


def test_tg_phone_probe_strict_isolation_and_14d_cache(tmp_path: Path) -> None:
    # Reject ALL outreach sessions and non-phone_checker files
    for bad in (
        "data/sessions/30.session",
        "/opt/crmtg/data/sessions/phone_checker_1.session",
        "sessions/vlad.session",
        "data/scraper_sessions/random_account.session",
    ):
        with pytest.raises(ValueError):
            tg_phone_probe.validate_isolated_checker_session(bad)

    good = tmp_path / "data" / "scraper_sessions" / "phone_checker_1.session"
    good.parent.mkdir(parents=True)
    good.write_bytes(b"")  # path-only validation check
    assert tg_phone_probe.validate_isolated_checker_session(good) == good.resolve()

    cache_file = tmp_path / "tg_phone_probe_cache.json"
    calls: list[list[str]] = []

    def fake_client(batch: list[str]) -> dict[str, dict[str, Any]]:
        calls.append(batch)
        return {
            "+14155550111": {
                "found": True,
                "tg_username": "founder_tg",
                "tg_id": 123456,
                "is_premium": False,
                "status": "found_with_username",
            }
        }

    r1 = tg_phone_probe.probe_phones_in_telegram(
        ["+1 415 555 0111"],
        session_path=good,
        cache_path=cache_file,
        client_fn=fake_client,
        now_ts=1_700_000_000.0,
    )
    assert r1["+14155550111"]["tg_username"] == "founder_tg"
    assert r1["+14155550111"]["cached"] is False
    assert len(calls) == 1

    # Second call within 14d hits cache (0 client calls)
    r2 = tg_phone_probe.probe_phones_in_telegram(
        ["+14155550111"],
        session_path=good,
        cache_path=cache_file,
        client_fn=fake_client,
        now_ts=1_700_000_000.0 + 3 * 86400,
    )
    assert r2["+14155550111"]["cached"] is True
    assert r2["+14155550111"]["tg_username"] == "founder_tg"
    assert len(calls) == 1


def test_budget_guard_supports_leadocean_and_canary_phone_first_dry_run(tmp_path: Path) -> None:
    assert budget_guard.normalize_billing_provider("leadocean.people.phone.find") == "treg"

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "run_canary10_leadgen.py"
    spec = importlib.util.spec_from_file_location("run_canary10_leadgen_pf", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    out_dir = tmp_path / "canary_pf"
    payload = mod.run_canary10(target=5, max_budget_usd=0.0, out_dir=out_dir, dry_run_discovery=True, mode="phone-first")
    assert payload["mode"] == "phone-first"
    assert payload["tracked_spend_usd"] == 0.0
    assert (out_dir / "canary10_report.md").is_file()
    md = (out_dir / "canary10_report.md").read_text(encoding="utf-8")
    assert "phone-first" in md and "tg_phone_hits" in md


def test_live_balance_checkpoint_halts_before_budget_cap_and_writes_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "run_canary10_leadgen.py"
    spec = importlib.util.spec_from_file_location("run_canary10_leadgen_stop", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    guard = mod.SpendGuard(max_budget_usd=2.50)
    assert guard._estimate_cost("hlrlookup.people.phone.validate") == 0.0
    assert guard._estimate_cost("hlrlookup.people.phone.network") > 0.0
    assert guard._estimate_cost("treg.people.phone.find") == 0.005

    delta = guard.sync_live_balance(20.00, 17.64, safety_cushion_usd=0.15)
    assert delta == pytest.approx(2.36)
    assert guard.halted is True
    assert guard.spent_usd >= 2.36
    assert len(guard.real_balance_checks) == 1

    # Balance sequence: initial=20.00, post-discovery=19.95, checkpoint#1 (after 3)=17.60 (halts!), final=17.60
    balances = iter([20.00, 19.95, 17.60, 17.60])
    monkeypatch.setattr(mod, "probe_treg_balance", lambda: next(balances))
    fake_cands = [
        {
            "vein": "A_app_store",
            "company_name": f"App {i}",
            "developer": f"Dev {i}",
            "domain": f"app{i}.com",
            "vertical": "Lifestyle",
            "geo": "US",
            "source": "apple_top_grossing_rss",
            "app_id": str(1000 + i),
            "page_id": "",
            "seed_signal": "test",
        }
        for i in range(6)
    ]
    monkeypatch.setattr(mod, "discover_vein_a_apps", lambda max_candidates=12: fake_cands)
    monkeypatch.setattr(mod, "discover_vein_b_meta_ads", lambda *a, **k: [])
    monkeypatch.setattr(mod, "discover_vein_c_ats_hirers", lambda *a, **k: [])

    seen_domains: list[str] = []
    import leadgen.freshness_gate as fg
    import leadgen.multi_dm_waterfall as mdm_mod
    import leadgen.online_activity as oa_mod

    def fake_fresh(name: str, dom: str, **kwargs: Any) -> dict[str, Any]:
        seen_domains.append(dom)
        return {"passed": True, "budget_proof": "test proof", "organic_gap": "no tiktok", "cost_usd": 0.0}

    def fake_dms(name: str, dom: str, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "name": f"Founder {dom}",
                "role": "CEO",
                "role_class": "economic_buyer",
                "contacts": {
                    "phone_e164": "+14155550111",
                    "tg": "@founder_test",
                    "ig": "https://instagram.com/founder_test",
                    "x": "https://x.com/founder_test",
                    "linkedin": "https://linkedin.com/in/founder-test",
                    "whatsapp_verif": {
                        "phone_e164": "+14155550111",
                        "carrier_type": "MOBILE_WIRELESS",
                        "current_carrier_name": "T-MOBILE USA INC.",
                        "is_mobile": True,
                        "is_support_rejected": False,
                        "wa_check_status": "requires_vps_whatsmeow",
                    },
                },
            },
            {
                "name": f"Growth {dom}",
                "role": "Head of Growth",
                "role_class": "operational_champion",
                "contacts": {"linkedin": "https://linkedin.com/in/growth-test"},
            },
        ]

    monkeypatch.setattr(fg, "check_company_freshness", fake_fresh)
    monkeypatch.setattr(mdm_mod, "find_company_decision_makers", fake_dms)
    monkeypatch.setattr(
        oa_mod,
        "check_dm_online_activity",
        lambda dm, **k: {"online_score": 60, "online_tier": "ACTIVE", "best_channel": "telegram"},
    )

    out_dir = tmp_path / "stop_test"
    payload = mod.run_canary10(
        target=10,
        max_budget_usd=2.50,
        out_dir=out_dir,
        dry_run_discovery=False,
        mode="phone-first",
        skip_tg_hunter=True,
    )
    assert payload["budget_halted"] is True
    assert seen_domains == ["app0.com", "app1.com", "app2.com"]
    assert payload["balance_delta_usd"] == pytest.approx(2.40)
    assert payload["tg_candidates_count"] == 0
    assert len(payload["real_balance_checks"]) == 2
    csv_path = out_dir / "phone_first_contacts.csv"
    assert csv_path.is_file()
    csv_text = csv_path.read_text(encoding="utf-8")
    assert "+14155550111" in csv_text and "@founder_test" in csv_text
    assert "T-MOBILE USA INC." in csv_text
    md_text = (out_dir / "canary10_report.md").read_text(encoding="utf-8")
    assert "Все найденные контакты ЛПР (Mobile / TG / IG / X)" in md_text
    assert "+14155550111" in md_text and "@founder_test" in md_text


def test_apollo_first_name_stubs_trigger_serper_xray_and_ig_x_omits_bad_num(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    serper_calls: list[dict[str, Any]] = []
    phone_calls: list[dict[str, Any]] = []

    def fake_treg(
        endpoint: str,
        *,
        method: str | None = None,
        data: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ):
        if endpoint == "apollo.people.search":
            return (
                200,
                {
                    "people": [
                        {"id": "a1", "first_name": "Ana", "name": "Ana", "title": "CEO"},
                        {"id": "a2", "first_name": "Judy", "name": "Judy", "title": "Head of Growth"},
                        {"id": "a3", "first_name": "Lani", "name": "Lani", "title": "CMO"},
                    ]
                },
                0.0,
            )
        if endpoint == "serper.web.search":
            body = dict(data or {})
            serper_calls.append(body)
            q = str(body.get("q") or "")
            if "site:linkedin.com/in" in q:
                return (
                    200,
                    {
                        "organic": [
                            {
                                "title": "Dave Navaro - CEO at Nav Ent | LinkedIn",
                                "link": "https://www.linkedin.com/in/dave-navaro-noise",
                                "snippet": "Leading Nav Ent studio",
                            },
                            {
                                "title": "Clara Ruiz - Founder at Navaro | LinkedIn",
                                "link": "https://www.linkedin.com/in/clara-ruiz-navaro",
                                "snippet": "Building trynavaro.com supplements",
                            },
                        ]
                    },
                    0.001,
                )
            # Founder IG/X search MUST omit num < 10
            assert "num" not in body or int(body["num"]) >= 10
            return (
                200,
                {
                    "organic": [
                        {"link": "https://x.com/clararuiz"},
                        {"link": "https://www.instagram.com/clararuiz_fit/"},
                    ]
                },
                0.001,
            )
        if endpoint == "treg.people.phone.find":
            phone_calls.append(dict(data or {}))
            assert headers and float(headers["X-Treg-Route-Max-Cost"]) <= 0.03 + 1e-9
            assert (data or {}).get("linkedin_url") or (
                (data or {}).get("first_name") and (data or {}).get("last_name")
            )
            return 200, {"output": {"phone": "+14155550199"}}, 0.005
        if endpoint == "hlrlookup.people.phone.validate":
            return (
                200,
                {"results": [{"error": "NONE", "telephone_number_type": "MOBILE", "original_network_details": {"name": "T-Mobile"}}]},
                0.0,
            )
        raise AssertionError(f"Unexpected call: {endpoint} {data}")

    dms = mdm.find_company_decision_makers(
        "Navaro: Skin & Health",
        "trynavaro.com",
        min_dms=2,
        max_dms=2,
        phone_first=True,
        phone_route_max_cost=0.03,
        budget_cap_usd=0.08,
        treg_fn=fake_treg,
    )
    assert any("site:linkedin.com/in" in c["q"] and '"Navaro"' in c["q"] for c in serper_calls)
    assert any("site:x.com" in c["q"] and "num" not in c for c in serper_calls)
    assert len(phone_calls) == 1
    assert phone_calls[0]["linkedin_url"] == "https://www.linkedin.com/in/clara-ruiz-navaro"
    names = [d["name"] for d in dms]
    assert "Clara Ruiz" in names
    assert "Dave Navaro" not in names
    clara = [d for d in dms if d["name"] == "Clara Ruiz"][0]
    assert clara["contacts"]["x"] == "https://x.com/clararuiz"
    assert clara["contacts"]["ig"] == "https://instagram.com/clararuiz_fit"
    stub_dm = [d for d in dms if d["name"] != "Clara Ruiz"][0]
    assert stub_dm["contacts"]["whatsapp_verif"]["wa_check_status"] == "skipped_no_identity"

    # Test --from-companies-json replay skips discovery/freshness, skips .edu, preserves mobile & adds IG/X
    seed_json = tmp_path / "seed.json"
    seed_json.write_text(
        json.dumps(
            {
                "companies": [
                    {
                        "vein": "A_app_store",
                        "company_name": "Edu Co",
                        "domain": "uni.edu",
                        "freshness": {"passed": True},
                        "decision_makers": [],
                    },
                    {
                        "vein": "A_app_store",
                        "company_name": "PURE: Dating",
                        "domain": "pure.app",
                        "freshness": {"passed": True, "budget_proof": "meta_ads:30_active"},
                        "decision_makers": [
                            {
                                "name": "Luka Dremelj",
                                "role": "CEO",
                                "contacts": {
                                    "phone_e164": "+491705805952",
                                    "linkedin": "https://www.linkedin.com/in/lukadremelj",
                                    "whatsapp_verif": {
                                        "phone_e164": "+491705805952",
                                        "is_mobile": True,
                                        "is_support_rejected": False,
                                        "carrier_type": "MOBILE",
                                        "current_carrier_name": "Telekom DE",
                                        "wa_check_status": "requires_vps_whatsmeow",
                                    },
                                },
                            }
                        ],
                    },
                ],
                "partial_phone_hits": [],
            }
        ),
        encoding="utf-8",
    )
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "run_canary10_leadgen.py"
    spec = importlib.util.spec_from_file_location("run_canary10_leadgen_replay", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    monkeypatch.setattr(mod, "probe_treg_balance", lambda: 19.62)
    monkeypatch.setattr(
        mod,
        "discover_vein_a_apps",
        lambda **k: (_ for _ in ()).throw(AssertionError("Discovery must be skipped in replay mode")),
    )
    monkeypatch.setattr(
        mod.SpendGuard,
        "call_with_cost",
        lambda self, ep, **kw: (
            200,
            {"organic": [{"link": "https://x.com/lukadremelj"}]},
            0.001,
        )
        if ep == "serper.web.search"
        else (_ for _ in ()).throw(AssertionError(f"Unexpected paid call on preserved mobile: {ep}")),
    )
    out_dir = tmp_path / "replay_out"
    res = mod.run_canary10(
        target=5,
        max_budget_usd=1.0,
        out_dir=out_dir,
        mode="phone-first",
        skip_tg_hunter=True,
        from_companies_json=seed_json,
    )
    assert res["funnel"]["candidates_raw"] == 1
    assert res["funnel"]["hlr_mobile_phones"] == 1
    assert res["funnel"]["ig_x_handles_found"] == 1
    preserved_dm = res["partial_phone_hits"][0]["decision_makers"][0]
    assert preserved_dm["contacts"]["phone_e164"] == "+491705805952"
    assert preserved_dm["contacts"]["x"] == "https://x.com/lukadremelj"


def test_tg_probe_rejects_stale_and_name_mismatch_and_accepts_recent_match(tmp_path: Path) -> None:
    class UserStatusLastMonth:
        pass

    class UserStatusEmpty:
        pass

    class UserStatusRecently:
        pass

    class UserStatusOffline:
        def __init__(self, ts: float) -> None:
            self.was_online = ts

    now = 1_700_000_000.0
    assert tg_phone_probe._classify_tg_user_status(UserStatusLastMonth(), now) == ("last_month", False)
    assert tg_phone_probe._classify_tg_user_status(UserStatusEmpty(), now) == ("long_time_ago", False)
    assert tg_phone_probe._classify_tg_user_status(UserStatusRecently(), now) == ("recently", True)
    assert tg_phone_probe._classify_tg_user_status(UserStatusOffline(now - 5 * 86400), now) == ("offline_5d", True)
    assert tg_phone_probe._classify_tg_user_status(UserStatusOffline(now - 30 * 86400), now) == ("offline_30d", False)

    stale = tg_phone_probe.evaluate_tg_probe_match(
        {"found": True, "tg_first_name": "Joshua", "tg_last_name": "Savinson", "tg_username": "jsavinson", "is_active_14d": False},
        "Josh Savinson",
    )
    assert stale["tg_name_match"] is True
    assert stale["tg_usable"] is False
    assert stale["tg_reject_reason"] == "stale_last_seen"

    mismatch = tg_phone_probe.evaluate_tg_probe_match(
        {"found": True, "tg_first_name": "Viktor", "tg_last_name": "Ivanov", "tg_username": "vik99", "is_active_14d": True},
        "Josh Savinson",
    )
    assert mismatch["tg_name_match"] is False
    assert mismatch["tg_usable"] is False
    assert mismatch["tg_reject_reason"] == "owner_name_mismatch"

    good_hit = tg_phone_probe.evaluate_tg_probe_match(
        {"found": True, "tg_first_name": "Joshua", "tg_last_name": "S", "tg_username": "jsavinson", "is_active_14d": True, "tg_last_seen_bucket": "recently"},
        "Josh Savinson",
    )
    assert good_hit["tg_name_match"] is True
    assert good_hit["tg_usable"] is True
    assert good_hit["tg_reject_reason"] == ""

    # Legacy cache entry without cache_schema_v >= 2 must be re-probed!
    import json

    sess = tmp_path / "data" / "scraper_sessions" / "phone_checker_1.session"
    sess.parent.mkdir(parents=True)
    sess.write_bytes(b"")
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "+447787180423": {
                    "found": True,
                    "tg_username": "jsavinson",
                    "tg_id": 123,
                    "is_premium": False,
                    "status": "found_with_username",
                    "cached_at": now,
                }
            }
        ),
        encoding="utf-8",
    )
    calls: list[list[str]] = []
    res = tg_phone_probe.probe_phones_in_telegram(
        ["+447787180423"],
        session_path=sess,
        cache_path=cache_file,
        client_fn=lambda batch: (
            calls.append(batch)
            or {
                "+447787180423": {
                    "found": True,
                    "tg_username": "jsavinson",
                    "tg_id": 123,
                    "tg_first_name": "Josh",
                    "tg_last_name": "Savinson",
                    "tg_last_seen_bucket": "recently",
                    "is_active_14d": True,
                }
            }
        ),
        now_ts=now + 60,
    )
    assert len(calls) == 1
    assert res["+447787180423"]["cache_schema_v"] == tg_phone_probe.CACHE_SCHEMA_VERSION
    assert res["+447787180423"]["is_active_14d"] is True


def test_trestle_owner_match_rejects_recycled_and_accepts_verizon_mobile() -> None:
    assert budget_guard.normalize_billing_provider("trestleiq.people.contact.verify") == "treg"

    def make_fake_treg(phone_info: dict[str, Any]):
        seen: list[str] = []

        def fake_treg(endpoint: str, **kw: Any):
            seen.append(endpoint)
            if endpoint == "treg.people.phone.find":
                return 200, {"output": {"phone": "+14079252402"}}, 0.005
            if endpoint == "hlrlookup.people.phone.validate":
                return (
                    200,
                    {"results": [{"error": "NONE", "telephone_number_type": "MOBILE_OR_LANDLINE", "original_network_details": {"name": "VERIZON"}}]},
                    0.0,
                )
            if endpoint == "trestleiq.people.contact.verify":
                assert kw.get("query") == {"name": "Ari Rezaei", "phone": "+14079252402"}
                return 200, {"phone": phone_info}, 0.03
            raise AssertionError(f"Unexpected endpoint (MNP should be skipped when Trestle runs): {endpoint}")

        return fake_treg, seen

    ok_fn, ok_seen = make_fake_treg(
        {"is_valid": True, "name_match": True, "line_type": "Mobile", "activity_score": 90, "contact_grade": "A"}
    )
    ph, _wa, verif, _cost = mdm.verify_lpr_phone_and_wa(
        "https://linkedin.com/in/ari",
        role_class="economic_buyer",
        full_name="Ari Rezaei",
        first_name="Ari",
        last_name="Rezaei",
        domain="bootcamp.com",
        remaining_budget=0.10,
        treg_fn=ok_fn,
        verify_owner_trestle=True,
    )
    assert ph == "+14079252402"
    assert verif["is_mobile"] is True
    assert verif["trestle_name_match"] is True
    assert verif["trestle_activity_score"] == 90.0
    assert "hlrlookup.people.phone.network" not in ok_seen

    bad_fn, _ = make_fake_treg(
        {"is_valid": True, "name_match": False, "line_type": "Mobile", "activity_score": 85, "contact_grade": "D"}
    )
    ph2, _wa2, v2, _ = mdm.verify_lpr_phone_and_wa(
        "https://linkedin.com/in/ari",
        role_class="economic_buyer",
        full_name="Ari Rezaei",
        domain="bootcamp.com",
        remaining_budget=0.10,
        treg_fn=bad_fn,
        verify_owner_trestle=True,
    )
    assert ph2 == "" and v2["is_mobile"] is False and v2["wa_check_status"] == "rejected_trestle_owner_mismatch"

    land_fn, _ = make_fake_treg(
        {"is_valid": True, "name_match": True, "line_type": "Landline", "activity_score": 85, "contact_grade": "B"}
    )
    ph3, _wa3, v3, _ = mdm.verify_lpr_phone_and_wa(
        "https://linkedin.com/in/ari",
        role_class="economic_buyer",
        full_name="Ari Rezaei",
        domain="bootcamp.com",
        remaining_budget=0.10,
        treg_fn=land_fn,
        verify_owner_trestle=True,
    )
    assert ph3 == "" and v3["is_mobile"] is False and v3["wa_check_status"] == "rejected_trestle_non_mobile"


def test_clean_ig_rejects_popular_and_serper_blocks_lookalike_companies() -> None:
    assert mdm._clean_ig_url("https://www.instagram.com/popular") == ""
    assert mdm._clean_ig_url("https://instagram.com/about/") == ""
    assert mdm._clean_ig_url("https://instagram.com/real_founder") == "https://instagram.com/real_founder"
    assert mdm._short_company_anchor("Calorie Counter - MyNetDiary", "mynetdiary.com") == "MyNetDiary"
    assert mdm._role_matches_company_strict("Founder & Owner, Sleep Cycle Center", "Texas clinic", "Sleep Cycle", "sleepcycle.com") is False
    assert mdm._role_matches_company_strict("Co-founder, Sweat Pants Agency", "Creative agency", "Sweat", "sweat.com") is False
    assert mdm._role_matches_company_strict("Founder of Advocare Care Management", "Pediatric care", "AdvoCare", "advocare.com") is False
    assert mdm._role_matches_company_strict("CEO at Sleep Cycle", "Leading sleepcycle.com app", "Sleep Cycle", "sleepcycle.com") is True


def test_ig_x_name_match_and_tg_probe_trestle_alias_fallback() -> None:
    def fake_serper(endpoint: str, **kw: Any):
        assert endpoint == "serper.web.search"
        return (
            200,
            {
                "organic": [
                    {"link": "https://x.com/jacobshamberger", "title": "Jacob Shamberger / X"},
                    {"link": "https://instagram.com/nutramax_labs", "title": "Nutramax Labs (@nutramax_labs)"},
                    {"link": "https://x.com/nadavmills", "title": "Nadav Mills (@nadavmills) / X"},
                    {"link": "https://instagram.com/thelizbradley", "title": "Liz Bradley"},
                ]
            },
            0.001,
        )

    fx, fig, _ = mdm._discover_founder_ig_x(
        {"name": "Nadav Mills", "last_name": "Mills"},
        "DOWN",
        "downapp.com",
        treg_fn=fake_serper,
        remaining_budget=0.01,
    )
    assert fx == "https://x.com/nadavmills"
    assert fig == ""  # rejects nutramax_labs & mismatched Liz Bradley

    fx2, fig2, _ = mdm._discover_founder_ig_x(
        {"name": "Keith Johnson", "last_name": "Johnson"},
        "Nutramax Laboratories",
        "dasuquin.com",
        treg_fn=fake_serper,
        remaining_budget=0.01,
    )
    assert fx2 == "" and fig2 == ""

    # Legacy Check 0 alias with NO username: accepted ONLY when phone_owner_verified=True AND active<=14d
    active_alias = {
        "found": True,
        "tg_username": "",
        "tg_first_name": "Check",
        "tg_last_name": "0",
        "tg_last_seen_bucket": "offline_2d",
        "is_active_14d": True,
    }
    unverified = tg_phone_probe.evaluate_tg_probe_match(active_alias, "Nadav Mills", phone_owner_verified=False)
    assert unverified["tg_usable"] is False and unverified["tg_reject_reason"] == "owner_name_mismatch"

    verified = tg_phone_probe.evaluate_tg_probe_match(active_alias, "Nadav Mills", phone_owner_verified=True)
    assert verified["tg_usable"] is True and verified["tg_name_match"] is True and verified["tg_reject_reason"] == ""

    stale_verified = tg_phone_probe.evaluate_tg_probe_match(
        {**active_alias, "tg_last_seen_bucket": "offline_94d", "is_active_14d": False},
        "Anushka Salinas",
        phone_owner_verified=True,
    )
    assert stale_verified["tg_usable"] is False and stale_verified["tg_reject_reason"] == "stale_last_seen"
