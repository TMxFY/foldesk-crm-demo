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
