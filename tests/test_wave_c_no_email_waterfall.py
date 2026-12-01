"""Tests for December 3-channel outreach routing in leadgen/contact_waterfall.py.

Locked December policy:
  - Cold Email (Warmbly) is OFF by default until February (`CRMTG_COLD_EMAIL_ENABLED` unset/falsy).
  - Priority:
      1. `telegram_dm` (verified personal TG only)
      2. `whatsapp_non_us` (WA-confirmed non-US phone; strict US/NANP +1 block)
      3. `x_dm_sidecar` (valid X handle for Maritime X-Sidecar)
      4. Email-only: `email_backlog` + `needs_messenger_bridge=True` when Cold Email is OFF
         (never routes to active Warmbly); `warmbly_email` ONLY when `CRMTG_COLD_EMAIL_ENABLED=1`.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from leadgen import contact_waterfall  # noqa: E402


def _empty_http(url: str, **kw: Any) -> SimpleNamespace:
    return SimpleNamespace(status_code=200, text="<html><body>No direct links</body></html>")


# ---------------------------------------------------------------------------
# 1. CRMTG_COLD_EMAIL_ENABLED env flag & explicit override
# ---------------------------------------------------------------------------


def test_cold_email_enabled_env_default_off_and_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)
    assert contact_waterfall.is_cold_email_enabled() is False

    for falsy in ("", "0", "false", "False", "no", "off", "  "):
        monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", falsy)
        assert contact_waterfall.is_cold_email_enabled() is False

    for truthy in ("1", "true", "TRUE", "yes", "on", " 1 "):
        monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", truthy)
        assert contact_waterfall.is_cold_email_enabled() is True

    # Explicit cold_email_enabled kwarg overrides environment both ways
    monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", "1")
    r_forced_off = contact_waterfall.resolve_preferred_outreach_route(
        {"work_email": "founder@brand.io"},
        cold_email_enabled=False,
    )
    assert r_forced_off["channel_route"] == "email_backlog"
    assert r_forced_off["needs_messenger_bridge"] is True
    assert r_forced_off["cold_email_enabled"] is False

    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)
    r_forced_on = contact_waterfall.resolve_preferred_outreach_route(
        {"work_email": "founder@brand.io"},
        cold_email_enabled=True,
    )
    assert r_forced_on["channel_route"] == "warmbly_email"
    assert r_forced_on["needs_messenger_bridge"] is False
    assert r_forced_on["cold_email_enabled"] is True


# ---------------------------------------------------------------------------
# 2. Priority 1: Verified Personal Telegram DM (`telegram_dm`)
# ---------------------------------------------------------------------------


def test_priority_1_verified_personal_tg_wins_over_wa_x_and_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)
    row = {
        "username": "@alex_founder",
        "entity_type": "user",
        "verified": True,
        "tg_handle_is_guessed": False,
        "phone": "+971509998877",
        "wa_verified": True,
        "whatsapp": "https://wa.me/971509998877",
        "founder_x": "https://x.com/alex_founder",
        "work_email": "alex@scalebrand.io",
    }
    snapshot = dict(row)

    route_off = contact_waterfall.resolve_preferred_outreach_route(row)
    assert row == snapshot  # must not mutate caller mapping
    assert route_off["channel_route"] == "telegram_dm"
    assert route_off["needs_messenger_bridge"] is False
    assert route_off["email_backlog"] is False
    assert route_off["route_target"] == "@alex_founder"
    assert route_off["active_channels"] == ["telegram_dm", "whatsapp_non_us", "x_dm_sidecar"]
    assert "warmbly" not in json.dumps(route_off).lower()

    # Even when Cold Email is ON, telegram_dm still has top priority
    monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", "1")
    route_on = contact_waterfall.resolve_preferred_outreach_route(row)
    assert route_on["channel_route"] == "telegram_dm"
    assert route_on["needs_messenger_bridge"] is False
    assert route_on["active_channels"] == [
        "telegram_dm",
        "whatsapp_non_us",
        "x_dm_sidecar",
        "warmbly_email",
    ]

    # Alternative verified TG representations also qualify
    for tg_row in (
        {"username": "alex_site", "tg_private_dm_verified": True},
        {"telegram_username": "alex_direct", "tg_bridge_match": "website_direct", "tg_handle_is_guessed": False},
        {"username": "nate_mtproto", "tg_handle_is_guessed": True, "mtproto_verified": True, "entity_type": "user"},
        {"telegram_url": "https://t.me/real_ceo", "entity_type": "user", "verified": True},
    ):
        res = contact_waterfall.resolve_preferred_outreach_route(tg_row, cold_email_enabled=False)
        assert res["channel_route"] == "telegram_dm"
        assert res["needs_messenger_bridge"] is False


def test_unverified_guessed_channel_or_bot_tg_never_routes_to_telegram_dm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)

    # 1) Guessed TG handle -> falls through to WA non-US
    r_guessed = contact_waterfall.resolve_preferred_outreach_route(
        {
            "username": "@Nate_Herk",
            "tg_handle_is_guessed": True,
            "tg_bridge_match": "founder_handle_confirmed",
            "phone": "+971509998877",
            "wa_verified": True,
        }
    )
    assert r_guessed["channel_route"] == "whatsapp_non_us"
    assert "telegram_dm" not in r_guessed["active_channels"]

    # 2) Unverified bare TG handle (no meta) -> falls through to X sidecar
    r_unverified = contact_waterfall.resolve_preferred_outreach_route(
        {
            "username": "ze_wang",
            "x_handle": "@ze_wang_x",
        }
    )
    assert r_unverified["channel_route"] == "x_dm_sidecar"
    assert r_unverified["route_target"] == "@ze_wang_x"

    # 3) Public channel / bot / explicit tg_private_dm_verified=False -> falls through to email_backlog
    for bad_tg_row in (
        {
            "username": "@fundingtraders",
            "entity_type": "channel",
            "subscribers": 4200,
            "work_email": "ops@fundingtraders.io",
        },
        {
            "username": "@SoftUGCHelperBot",
            "tg_private_dm_verified": True,
            "work_email": "team@brand.io",
        },
        {
            "username": "alex_rejected",
            "entity_type": "user",
            "verified": True,
            "tg_private_dm_verified": False,
            "work_email": "alex@brand.io",
        },
        {
            "telegram_url": "https://t.me/+AbCdEfGh",
            "verified": True,
            "work_email": "invite@brand.io",
        },
    ):
        res = contact_waterfall.resolve_preferred_outreach_route(bad_tg_row)
        assert res["channel_route"] == "email_backlog"
        assert res["needs_messenger_bridge"] is True
        assert "telegram_dm" not in res["active_channels"]


# ---------------------------------------------------------------------------
# 3. Priority 2: WA-Confirmed Non-US Phone (`whatsapp_non_us`) & US +1 Block
# ---------------------------------------------------------------------------


def test_priority_2_whatsapp_non_us_wins_over_x_and_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)

    # WAHA-verified UAE phone beats X and email
    r_gcc = contact_waterfall.resolve_preferred_outreach_route(
        {
            "phone": "+971509998877",
            "wa_verified": True,
            "founder_x": "https://x.com/dubai_founder",
            "work_email": "zaid@dubaiwhale.ae",
        }
    )
    assert r_gcc["channel_route"] == "whatsapp_non_us"
    assert r_gcc["needs_messenger_bridge"] is False
    assert r_gcc["route_target"] == "+971509998877"
    assert r_gcc["active_channels"] == ["whatsapp_non_us", "x_dm_sidecar"]

    # Other valid WA-confirmed non-US formats (UK wa_exists, DE wa_jid, GE explicit wa.me)
    for wa_row, expected_phone in (
        ({"phone": "+447700900123", "wa_exists": True}, "+447700900123"),
        ({"wa_jid": "491701234567@c.us"}, "+491701234567"),
        ({"whatsapp": "https://wa.me/995599123456"}, "+995599123456"),
    ):
        res = contact_waterfall.resolve_preferred_outreach_route(wa_row)
        assert res["channel_route"] == "whatsapp_non_us"
        assert res["route_target"] == expected_phone
        assert res["needs_messenger_bridge"] is False

    # Bare unverified non-US phone (no WAHA confirmation / no wa.me link) MUST NOT route to whatsapp_non_us
    r_bare = contact_waterfall.resolve_preferred_outreach_route(
        {
            "phone": "+447700900321",
            "x_handle": "@london_founder",
            "work_email": "founder@londonco.co.uk",
        }
    )
    assert r_bare["channel_route"] == "x_dm_sidecar"
    assert "whatsapp_non_us" not in r_bare["active_channels"]

    # Refuted WA check (wa_verified=False / wa_exists=False) MUST NOT route to whatsapp_non_us even with whatsapp URL
    r_refuted = contact_waterfall.resolve_preferred_outreach_route(
        {
            "phone": "+447700900321",
            "whatsapp": "https://wa.me/447700900321",
            "wa_verified": False,
            "wa_exists": False,
            "work_email": "founder@londonco.co.uk",
        }
    )
    assert r_refuted["channel_route"] == "email_backlog"
    assert r_refuted["needs_messenger_bridge"] is True


@pytest.mark.parametrize(
    "us_fields",
    [
        {"phone": "+14155550199", "wa_verified": True},
        {"phone": "+1 (415) 555-0199", "wa_verified": True},
        {"phone": "0014155550199", "wa_verified": True},
        {"phone": "+0014155550199", "wa_verified": True},
        {"phone": "00 1 415 555 0199", "wa_verified": True},
        {"phone": "011 1 415 555 0199", "wa_verified": True},
        {"whatsapp": "https://wa.me/14155550199", "wa_verified": True},
        {"wa_jid": "14155550199@c.us", "wa_verified": True},
        {"phone": "(415) 555-0199", "country": "US", "wa_verified": True},
        {"phone": "+971509998877", "wa_skipped_us": True, "wa_verified": True},
    ],
)
def test_us_plus_one_phone_strictly_never_routes_to_whatsapp_non_us(
    us_fields: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)
    monkeypatch.setenv("CRMTG_BLOCK_US_COLD_WA", "1")

    # 1) When CRMTG_BLOCK_US_COLD_WA=1, US phone + X handle falls back to x_dm_sidecar
    r_x = contact_waterfall.resolve_preferred_outreach_route(
        {**us_fields, "x_handle": "@Dre_Ghost_", "work_email": "founder@usbrand.com"}
    )
    assert r_x["channel_route"] == "x_dm_sidecar"
    assert "whatsapp_non_us" not in r_x["active_channels"]
    assert r_x["needs_messenger_bridge"] is False

    # 2) US phone + email only (Cold Email OFF) -> email_backlog + needs_messenger_bridge=True
    r_email_off = contact_waterfall.resolve_preferred_outreach_route(
        {**us_fields, "work_email": "founder@usbrand.com"}
    )
    assert r_email_off["channel_route"] == "email_backlog"
    assert r_email_off["needs_messenger_bridge"] is True
    assert "whatsapp_non_us" not in r_email_off["active_channels"]
    assert "warmbly" not in json.dumps(r_email_off).lower()

    # 3) US phone + email only (Cold Email ON) -> warmbly_email
    r_email_on = contact_waterfall.resolve_preferred_outreach_route(
        {**us_fields, "work_email": "founder@usbrand.com"},
        cold_email_enabled=True,
    )
    assert r_email_on["channel_route"] == "warmbly_email"
    assert r_email_on["needs_messenger_bridge"] is False

    # 4) US phone alone (no TG, no X, no email) -> none + needs_messenger_bridge=True
    r_only = contact_waterfall.resolve_preferred_outreach_route(dict(us_fields))
    assert r_only["channel_route"] == "none"
    assert r_only["needs_messenger_bridge"] is True
    assert r_only["route_reason"] == "us_phone_wa_blocked"


# ---------------------------------------------------------------------------
# 4. Priority 3: Maritime X-Sidecar (`x_dm_sidecar`)
# ---------------------------------------------------------------------------


def test_priority_3_x_dm_sidecar_valid_handles_and_reserved_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)

    for x_row, expected in (
        ({"x_handle": "@Dre_Ghost_"}, "@Dre_Ghost_"),
        ({"x_handle": "Dre_Ghost_"}, "@Dre_Ghost_"),
        ({"founder_x": "https://x.com/Dre_Ghost_"}, "@Dre_Ghost_"),
        ({"twitter_url": "https://twitter.com/founder_ai?s=21"}, "@founder_ai"),
        ({"social_verified": [{"platform": "x", "handle": "brand_ceo"}]}, "@brand_ceo"),
    ):
        res = contact_waterfall.resolve_preferred_outreach_route(
            {**x_row, "work_email": "ceo@brand.io"},
            cold_email_enabled=True,  # X sidecar beats warmbly_email even when Cold Email is ON!
        )
        assert res["channel_route"] == "x_dm_sidecar"
        assert res["route_target"] == expected
        assert res["needs_messenger_bridge"] is False
        assert res["active_channels"] == ["x_dm_sidecar", "warmbly_email"]

    # Invalid / reserved X values fall through to email_backlog when Cold Email is OFF
    for bad_x_row in (
        {"founder_x": "https://x.com/home"},
        {"founder_x": "https://x.com/intent/tweet"},
        {"founder_x": "https://x.com/i/flow/login"},
        {"x_handle": "settings"},
        {"x_handle": "status"},
        {"x_handle": "waytoolongxhandle123456"},
        {"founder_x": "https://linkedin.com/in/founder"},
        {"founder_x": "https://evil.com/x.com/spoofed"},
    ):
        res = contact_waterfall.resolve_preferred_outreach_route(
            {**bad_x_row, "work_email": "ceo@brand.io"}
        )
        assert res["channel_route"] == "email_backlog"
        assert res["needs_messenger_bridge"] is True
        assert "x_dm_sidecar" not in res["active_channels"]


# ---------------------------------------------------------------------------
# 5. Priority 4: Cold Email OFF (`email_backlog`) vs ON (`warmbly_email`)
# ---------------------------------------------------------------------------


def test_email_only_cold_email_off_vs_on_and_invalid_emails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)

    # Default OFF: email-only -> email_backlog + needs_messenger_bridge=True (NEVER active warmbly)
    r_off = contact_waterfall.resolve_preferred_outreach_route(
        {"company": "ScaleBrand", "project_url": "https://scalebrand.io", "work_email": "elena@scalebrand.io"}
    )
    assert r_off == {
        "channel_route": "email_backlog",
        "needs_messenger_bridge": True,
        "email_backlog": True,
        "cold_email_enabled": False,
        "active_channels": [],
        "route_target": "elena@scalebrand.io",
        "route_reason": "cold_email_disabled_email_backlog",
    }
    assert "warmbly" not in json.dumps(r_off).lower()

    # CRMTG_COLD_EMAIL_ENABLED=1: email-only -> warmbly_email
    monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", "1")
    r_on = contact_waterfall.resolve_preferred_outreach_route(
        {"company": "ScaleBrand", "project_url": "https://scalebrand.io", "work_email": "elena@scalebrand.io"}
    )
    assert r_on == {
        "channel_route": "warmbly_email",
        "needs_messenger_bridge": False,
        "email_backlog": False,
        "cold_email_enabled": True,
        "active_channels": ["warmbly_email"],
        "route_target": "elena@scalebrand.io",
        "route_reason": "cold_email_enabled_warmbly",
    }

    # Disposable / automated / bounced-invalid emails NEVER route to warmbly_email or email_backlog
    for bad_email_row in (
        {"work_email": "noreply@scalebrand.io"},
        {"email": "trash@mailinator.com"},
        {"work_email": "bounced@scalebrand.io", "email_verify_status": "invalid"},
        {"company": "EmptyCo"},
    ):
        res = contact_waterfall.resolve_preferred_outreach_route(bad_email_row)
        assert res["channel_route"] == "none"
        assert res["needs_messenger_bridge"] is True
        assert res["email_backlog"] is False


# ---------------------------------------------------------------------------
# 6. End-to-end wiring inside enrich_lead_contacts
# ---------------------------------------------------------------------------


def test_enrich_lead_contacts_wires_outreach_route_across_all_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)

    # A) Verified website TG -> telegram_dm
    out_tg = contact_waterfall.enrich_lead_contacts(
        {"id": "e2e_tg", "company": "RealBrand", "project_url": "https://realbrand.io", "icp_score": 88},
        allow_paid_tier2=False,
        http_get_fn=lambda url, **kw: SimpleNamespace(
            status_code=200,
            text='<a href="https://t.me/alex_realbrand">TG</a><a href="https://x.com/alex_real">X</a>',
        ),
        tg_bridge_fn=lambda r: r,
    )
    assert out_tg["channel_route"] == "telegram_dm"
    assert out_tg["needs_messenger_bridge"] is False
    assert out_tg["email_backlog"] is False
    assert out_tg["outreach_route"]["channel_route"] == "telegram_dm"

    # B) WA-confirmed non-US phone -> whatsapp_non_us
    out_wa = contact_waterfall.enrich_lead_contacts(
        {
            "id": "e2e_wa",
            "company": "RiyadhGlow",
            "project_url": "https://riyadhglow.ae",
            "phone": "+971509998877",
            "founder_x": "https://x.com/riyadhglow",
            "work_email": "founder@riyadhglow.ae",
            "icp_score": 90,
        },
        allow_paid_tier2=False,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: r,
        waha_check_fn=lambda p: {"phone": p, "exists": True, "jid": "971509998877@c.us", "checked": True, "error": ""},
    )
    assert out_wa["channel_route"] == "whatsapp_non_us"
    assert out_wa["needs_messenger_bridge"] is False
    assert out_wa["route_target"] == "+971509998877"

    # C) With opt-in CRMTG_BLOCK_US_COLD_WA=1, US +1 phone (including +001) skips WAHA & routes to x_dm_sidecar;
    #    with default unblocked WAHA mode, WA-verified +1 routes cleanly to whatsapp_non_us
    waha_calls: list[str] = []

    def spy_waha(phone: str) -> dict[str, Any]:
        waha_calls.append(phone)
        return {"phone": phone, "exists": True, "jid": f"{phone.lstrip('+')}@c.us", "checked": True, "error": ""}

    monkeypatch.setenv("CRMTG_BLOCK_US_COLD_WA", "1")
    out_us_x = contact_waterfall.enrich_lead_contacts(
        {
            "id": "e2e_us_x",
            "company": "USBrand",
            "project_url": "https://usbrand.com",
            "phone": "+0014155550199",
            "x_handle": "@Dre_Ghost_",
            "work_email": "ceo@usbrand.com",
            "icp_score": 90,
        },
        allow_paid_tier2=False,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: r,
        waha_check_fn=spy_waha,
    )
    assert waha_calls == []
    assert out_us_x["wa_skipped_us"] is True
    assert out_us_x["channel_route"] == "x_dm_sidecar"
    assert out_us_x["route_target"] == "@Dre_Ghost_"
    assert out_us_x["needs_messenger_bridge"] is False
    monkeypatch.delenv("CRMTG_BLOCK_US_COLD_WA", raising=False)

    # D) Email-only via treg cascade: Cold Email OFF -> email_backlog + needs_messenger_bridge=True
    def treg_email_only(ep: str, **kw: Any) -> dict[str, Any]:
        if ep == "apollo.people.bulk_enrich":
            return {"matches": [{"email": "elena@scalebrand.io"}], "_treg": {"cost_usd": 0.026}}
        if ep == "treg.people.email.verify":
            return {"output": {"status": "valid"}, "_treg": {"cost_usd": 0.00075}}
        return {}

    out_email_off = contact_waterfall.enrich_lead_contacts(
        {
            "id": "e2e_email_off",
            "company": "ScaleBrand",
            "project_url": "https://scalebrand.io",
            "founder_name": "Elena Ross",
            "founder_linkedin": "https://www.linkedin.com/in/elena-ross-sb",
            "icp_score": 82,
        },
        http_get_fn=_empty_http,
        treg_fn=treg_email_only,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
    )
    assert out_email_off["work_email"] == "elena@scalebrand.io"
    assert out_email_off["channel_route"] == "email_backlog"
    assert out_email_off["needs_messenger_bridge"] is True
    assert out_email_off["email_backlog"] is True
    assert "warmbly" not in json.dumps(out_email_off["outreach_route"]).lower()

    # E) Same email-only lead with CRMTG_COLD_EMAIL_ENABLED=1 -> warmbly_email
    monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", "1")
    out_email_on = contact_waterfall.enrich_lead_contacts(
        {
            "id": "e2e_email_on",
            "company": "ScaleBrand",
            "project_url": "https://scalebrand.io",
            "founder_name": "Elena Ross",
            "founder_linkedin": "https://www.linkedin.com/in/elena-ross-sb",
            "icp_score": 82,
        },
        http_get_fn=_empty_http,
        treg_fn=treg_email_only,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
    )
    assert out_email_on["work_email"] == "elena@scalebrand.io"
    assert out_email_on["channel_route"] == "warmbly_email"
    assert out_email_on["needs_messenger_bridge"] is False
    assert out_email_on["email_backlog"] is False


# ---------------------------------------------------------------------------
# 7. Sacred Rules & Anti-Split-Brain check
# ---------------------------------------------------------------------------


def test_no_email_waterfall_sacred_rules() -> None:
    src = (WORKTREE_ROOT / "leadgen" / "contact_waterfall.py").read_text(encoding="utf-8")
    assert "creatoros" not in src.lower()
    assert "PYTEST_CURRENT_TEST" not in src
    assert 'sys.modules["pytest"]' not in src and "sys.modules['pytest']" not in src
