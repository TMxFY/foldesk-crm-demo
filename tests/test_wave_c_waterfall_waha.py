"""Tests for Wave C: self-hosted WAHA Core client, pay-per-call treg email cascade,
Tier-1 Mobile Gate (ICP >= 85), and Strict Private-DM-Only TG Guard.
"""
from __future__ import annotations

from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Any

import pytest
import requests

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from leadgen import contact_waterfall, waha_client  # noqa: E402


def _empty_http(url: str, **kw: Any) -> SimpleNamespace:
    return SimpleNamespace(status_code=200, text="<html><body>No direct links</body></html>")


# ---------------------------------------------------------------------------
# 1. deploy/waha/docker-compose.yml hardening
# ---------------------------------------------------------------------------


def test_waha_docker_compose_hardened_localhost_config() -> None:
    compose_path = WORKTREE_ROOT / "deploy" / "waha" / "docker-compose.yml"
    assert compose_path.is_file(), "Missing deploy/waha/docker-compose.yml"
    raw = compose_path.read_text(encoding="utf-8")

    assert "devlikeapro/waha:latest" in raw
    assert "127.0.0.1:3088:3000" in raw
    assert "0.0.0.0:3088" not in raw
    assert "restart: unless-stopped" in raw
    assert "./data:/app/.sessions" in raw
    assert "${WAHA_API_KEY" in raw
    assert "healthcheck:" in raw
    assert "WAHA_API_KEY_EXCLUDE_PATH" in raw
    assert "creatoros" not in raw.lower()
    # Ensure no bare public port binding like `- "3088:3000"`
    assert not re.search(r'^\s*-\s*["\']?3088:3000', raw, re.M)


# ---------------------------------------------------------------------------
# 2. leadgen/waha_client.py (normalization, headers, dedup, fail-open)
# ---------------------------------------------------------------------------


def test_waha_client_check_exists_normalization_headers_and_parsing() -> None:
    seen_calls: list[dict[str, Any]] = []

    def fake_get(url: str, *, params=None, headers=None, timeout=None) -> SimpleNamespace:
        seen_calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        phone_digits = (params or {}).get("phone", "")
        if phone_digits == "447700900123":
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"numberExists": True, "chatId": "447700900123@c.us"},
            )
        if phone_digits == "971501234567":
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"numberExists": False},
            )
        if phone_digits == "491701234567":
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"exists": True},
            )
        return SimpleNamespace(status_code=200, json=lambda: {"numberExists": False})

    r_uk = waha_client.check_whatsapp_exists(
        "+44 7700 900123",
        base_url="http://127.0.0.1:3088/",
        api_key="secret-waha-key",
        session="default",
        http_get_fn=fake_get,
        timeout=4.0,
    )
    assert r_uk == {
        "phone": "+447700900123",
        "exists": True,
        "jid": "447700900123@c.us",
        "checked": True,
        "error": "",
    }
    assert seen_calls[0]["url"] == "http://127.0.0.1:3088/api/contacts/check-exists"
    assert seen_calls[0]["params"] == {"phone": "447700900123", "session": "default"}
    assert seen_calls[0]["headers"]["X-Api-Key"] == "secret-waha-key"
    assert seen_calls[0]["timeout"] == pytest.approx(4.0)

    r_uae = waha_client.check_whatsapp_exists(
        "00971 50 123 4567",
        base_url="http://127.0.0.1:3088",
        api_key="secret-waha-key",
        http_get_fn=fake_get,
    )
    assert r_uae == {
        "phone": "+971501234567",
        "exists": False,
        "jid": "",
        "checked": True,
        "error": "",
    }

    r_de = waha_client.check_whatsapp_exists(
        "https://wa.me/491701234567",
        base_url="http://127.0.0.1:3088",
        http_get_fn=fake_get,
    )
    assert r_de["phone"] == "+491701234567"
    assert r_de["exists"] is True
    assert r_de["jid"] == "491701234567@c.us"
    assert r_de["checked"] is True

    # Invalid inputs -> zero HTTP calls
    before_invalid = len(seen_calls)
    for bad in ("", "123", "0000000000", "2026-11-30"):
        res_bad = waha_client.check_whatsapp_exists(
            bad,
            base_url="http://127.0.0.1:3088",
            http_get_fn=fake_get,
        )
        assert res_bad["checked"] is False
        assert res_bad["exists"] is None
        assert res_bad["error"] == "invalid_phone"
    assert len(seen_calls) == before_invalid

    # US +1 detection
    assert waha_client.is_us_phone("+1 (415) 555-0199") is True
    assert waha_client.is_us_phone("0014155550199") is True
    assert waha_client.is_us_phone("+447700900123") is False
    assert waha_client.is_us_phone("+971501234567") is False


def test_waha_client_fail_open_when_unset_unreachable_or_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WAHA_BASE_URL", raising=False)
    http_called = False

    def boom_get(*_a: Any, **_kw: Any) -> Any:
        nonlocal http_called
        http_called = True
        raise AssertionError("HTTP must not be called when WAHA_BASE_URL is unset")

    r_unset = waha_client.check_whatsapp_exists("+447700900123", http_get_fn=boom_get)
    assert r_unset == {
        "phone": "+447700900123",
        "exists": None,
        "jid": "",
        "checked": False,
        "error": "waha_base_url_unset",
    }
    assert http_called is False

    # Connection error -> graceful fail-open, NEVER fabricates exists=True
    def conn_err(*_a: Any, **_kw: Any) -> Any:
        raise requests.ConnectionError("refused")

    r_down = waha_client.check_whatsapp_exists(
        "+447700900123",
        base_url="http://127.0.0.1:3088",
        http_get_fn=conn_err,
    )
    assert r_down["checked"] is False
    assert r_down["exists"] is None
    assert r_down["error"].startswith("request_error:")

    # HTTP 500 & 401 -> fail-open
    r_500 = waha_client.check_whatsapp_exists(
        "+447700900123",
        base_url="http://127.0.0.1:3088",
        http_get_fn=lambda *_a, **_kw: SimpleNamespace(status_code=500, text="err"),
    )
    assert r_500["checked"] is False
    assert r_500["exists"] is None
    assert r_500["error"] == "http_500"

    # Malformed / missing field -> fail-open (ZERO fake positives)
    r_missing = waha_client.check_whatsapp_exists(
        "+447700900123",
        base_url="http://127.0.0.1:3088",
        http_get_fn=lambda *_a, **_kw: SimpleNamespace(status_code=200, json=lambda: {"status": "ok"}),
    )
    assert r_missing["checked"] is False
    assert r_missing["exists"] is None
    assert r_missing["error"] == "missing_exists_field"


def test_waha_client_batch_dedup_and_unreachable_short_circuit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WAHA_BASE_URL", raising=False)
    # 1) Unset WAHA_BASE_URL batch -> zero HTTP calls, fail-open for unique normalized phones
    unset_batch = waha_client.batch_check_whatsapp_exists(
        ["+44 7700 900123", "+447700900123", "00447700900123", "+971501234567", "bad"]
    )
    assert set(unset_batch.keys()) == {"+447700900123", "+971501234567"}
    assert all(v["checked"] is False and v["error"] == "waha_base_url_unset" for v in unset_batch.values())

    # 2) Active WAHA batch deduplicates equivalent E.164 formats into a single HTTP request
    queried: list[str] = []

    def fake_batch_get(url: str, *, params=None, headers=None, timeout=None) -> SimpleNamespace:
        p = (params or {}).get("phone", "")
        queried.append(p)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"numberExists": p == "447700900123", "chatId": f"{p}@c.us" if p == "447700900123" else ""},
        )

    batch_res = waha_client.batch_check_whatsapp_exists(
        ["+44 7700 900123", "+447700900123", "00447700900123", "+971 50 123 4567", ""],
        base_url="http://127.0.0.1:3088",
        http_get_fn=fake_batch_get,
    )
    assert queried == ["447700900123", "971501234567"]
    assert batch_res["+447700900123"]["exists"] is True
    assert batch_res["+447700900123"]["checked"] is True
    assert batch_res["+971501234567"]["exists"] is False
    assert batch_res["+971501234567"]["checked"] is True

    # 3) Unreachable host short-circuits after 3 consecutive connection failures
    fail_attempts = 0

    def always_down(*_a: Any, **_kw: Any) -> Any:
        nonlocal fail_attempts
        fail_attempts += 1
        raise requests.ConnectionError("down")

    down_res = waha_client.batch_check_whatsapp_exists(
        [f"+44770090010{i}" for i in range(5)],
        base_url="http://127.0.0.1:3088",
        http_get_fn=always_down,
    )
    assert fail_attempts == 3
    assert len(down_res) == 5
    assert all(v["checked"] is False and v["exists"] is None for v in down_res.values())
    assert down_res["+447700900104"]["error"] == "waha_unreachable"


# ---------------------------------------------------------------------------
# 3. treg Email Cascade (apollo.people.bulk_enrich / findymail / treg.people.email.find + verify)
# ---------------------------------------------------------------------------


def test_treg_email_cascade_runs_ahead_of_mobile_and_verifies_emails() -> None:
    # A) Apollo bulk_enrich hits -> verified via treg.people.email.verify -> runs BEFORE mobile lookups
    order_a: list[tuple[str, dict[str, Any]]] = []

    def treg_apollo_hit(ep: str, **kw: Any) -> dict[str, Any]:
        order_a.append((ep, kw))
        if ep == "apollo.people.bulk_enrich":
            # Verify email-only (NEVER requests reveal_phone_number)
            assert "reveal_phone_number" not in (kw.get("query") or {})
            assert "reveal_phone_number" not in (kw.get("data") or {})
            return {
                "matches": [
                    {"first_name": "Elena", "last_name": "Ross", "email": "elena@scalebrand.io"}
                ],
                "_treg": {"cost_usd": 0.026},
            }
        if ep == "treg.people.email.verify":
            return {"output": {"status": "valid"}, "_treg": {"cost_usd": 0.00075}}
        return {}

    out_a = contact_waterfall.enrich_lead_contacts(
        {
            "id": "email_casc_a",
            "company": "ScaleBrand",
            "project_url": "https://scalebrand.io",
            "founder_name": "Elena Ross",
            "founder_linkedin": "https://www.linkedin.com/in/elena-ross-sb",
            "icp_score": 88,
        },
        http_get_fn=_empty_http,
        treg_fn=treg_apollo_hit,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
    )
    eps_a = [ep for ep, _ in order_a]
    assert "apollo.people.bulk_enrich" in eps_a
    assert "treg.people.email.verify" in eps_a
    assert "findymail.search.name" not in eps_a
    assert "treg.people.email.find" not in eps_a
    # Email cascade MUST run strictly ahead of phone lookups!
    assert eps_a.index("apollo.people.bulk_enrich") < eps_a.index("crawl4ai.people.phone.find")
    assert eps_a.index("treg.people.email.verify") < eps_a.index("crawl4ai.people.phone.find")
    assert out_a["work_email"] == "elena@scalebrand.io"
    assert out_a["email_verified"] is True
    assert out_a["email_verify_status"] == "valid"
    assert out_a["email_source"] == "apollo.people.bulk_enrich"

    # B) Apollo returns an invalid/bounced email -> verify rejects it -> cascades to Findymail -> valid!
    eps_b: list[str] = []

    def treg_apollo_bounce_then_findymail(ep: str, **kw: Any) -> dict[str, Any]:
        eps_b.append(ep)
        if ep == "apollo.people.bulk_enrich":
            return {"matches": [{"email": "old-bounce@glowapp.io"}], "_treg": {"cost_usd": 0.0}}
        if ep == "findymail.search.name":
            assert kw.get("data") == {"name": "Liam Chen", "domain": "glowapp.io"}
            return {"contact": {"email": "liam@glowapp.io"}, "_treg": {"cost_usd": 0.0198}}
        if ep == "treg.people.email.verify":
            em = (kw.get("data") or {}).get("email", "")
            if em == "old-bounce@glowapp.io":
                return {"output": {"status": "invalid"}, "_treg": {"cost_usd": 0.00075}}
            return {"output": {"status": "deliverable"}, "_treg": {"cost_usd": 0.00075}}
        return {}

    out_b = contact_waterfall.enrich_lead_contacts(
        {
            "id": "email_casc_b",
            "company": "GlowApp",
            "project_url": "https://glowapp.io",
            "founder_name": "Liam Chen",
            "founder_linkedin": "https://www.linkedin.com/in/liam-chen-ga",
            "icp_score": 82,
        },
        http_get_fn=_empty_http,
        treg_fn=treg_apollo_bounce_then_findymail,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
    )
    assert "apollo.people.bulk_enrich" in eps_b
    assert "findymail.search.name" in eps_b
    assert "treg.people.email.find" not in eps_b
    assert out_b["work_email"] == "liam@glowapp.io"
    assert out_b["email_verified"] is True
    assert out_b["email_source"] == "findymail.search.name"

    # C) Both Apollo & Findymail miss -> falls through to routed treg.people.email.find + verify
    eps_c: list[str] = []

    def treg_routed_email_hit(ep: str, **kw: Any) -> dict[str, Any]:
        eps_c.append(ep)
        if ep == "treg.people.email.find":
            return {"output": {"email": "nina@novaai.io"}, "_treg": {"cost_usd": 0.00095}}
        if ep == "treg.people.email.verify":
            return {"output": {"valid": True}, "_treg": {"cost_usd": 0.00075}}
        return {}

    out_c = contact_waterfall.enrich_lead_contacts(
        {
            "id": "email_casc_c",
            "company": "NovaAI",
            "project_url": "https://novaai.io",
            "founder_name": "Nina Park",
            "founder_linkedin": "https://www.linkedin.com/in/nina-park-na",
            "icp_score": 82,
        },
        http_get_fn=_empty_http,
        treg_fn=treg_routed_email_hit,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
    )
    assert "apollo.people.bulk_enrich" in eps_c
    assert "findymail.search.name" in eps_c
    assert "treg.people.email.find" in eps_c
    assert "treg.people.email.verify" in eps_c
    assert out_c["work_email"] == "nina@novaai.io"
    assert out_c["email_verified"] is True
    assert out_c["email_source"] == "treg.people.email.find"


# ---------------------------------------------------------------------------
# 4. Tier-1 Mobile Gate: MOBILE_ENRICH_MIN_ICP = 85
# ---------------------------------------------------------------------------


def test_tier1_mobile_gate_blocks_expensive_mobile_below_icp_85() -> None:
    assert contact_waterfall.MOBILE_ENRICH_MIN_ICP == 85
    assert contact_waterfall.is_mobile_enrich_allowed(84) is False
    assert contact_waterfall.is_mobile_enrich_allowed(85) is True
    assert contact_waterfall.is_mobile_enrich_allowed(84, is_super_whale=True) is True

    # Lead with ICP 84 under Wave C config: email cascade runs, expensive mobile lookups NEVER run!
    calls_84: list[str] = []

    def treg_84(ep: str, **kw: Any) -> dict[str, Any]:
        calls_84.append(ep)
        if ep == "treg.people.email.find":
            return {"output": {"email": "omar@midtier.io"}, "_treg": {"cost_usd": 0.00095}}
        if ep == "treg.people.email.verify":
            return {"output": {"status": "valid"}, "_treg": {"cost_usd": 0.00075}}
        if ep == "contactout.people.phone.available":
            return {"status_code": 200, "profile": {"phone": True}}
        if ep in ("treg.people.phone.find", "contactout.people.contact.phone"):
            raise AssertionError(f"Expensive mobile lookup {ep} MUST NOT run for ICP 84 (< 85)!")
        return {}

    out_84 = contact_waterfall.enrich_lead_contacts(
        {
            "id": "mid_84",
            "company": "MidTier",
            "project_url": "https://midtier.io",
            "founder_name": "Omar Tariq",
            "founder_linkedin": "https://www.linkedin.com/in/omar-tariq-mt",
            "icp_score": 84,
        },
        cfg={"whales": {"mobile_enrich_min_icp": 85}},
        http_get_fn=_empty_http,
        treg_fn=treg_84,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
    )
    assert out_84["work_email"] == "omar@midtier.io"
    assert out_84["email_verified"] is True
    assert "treg.people.phone.find" not in calls_84
    assert "contactout.people.contact.phone" not in calls_84
    assert out_84["mobile_gate_blocked"] is True
    assert out_84["mobile_gate_min_icp"] == 85

    # Even with cfg=None, treg.people.phone.find is blocked for ICP < 85!
    calls_82_default: list[str] = []

    def treg_82_default(ep: str, **kw: Any) -> dict[str, Any]:
        calls_82_default.append(ep)
        if ep == "treg.people.phone.find":
            raise AssertionError("treg.people.phone.find MUST NOT run for ICP 82 (< MOBILE_ENRICH_MIN_ICP=85)")
        return {}

    out_82 = contact_waterfall.enrich_lead_contacts(
        {
            "id": "mid_82",
            "company": "EightyTwo",
            "project_url": "https://eightytwo.io",
            "founder_name": "Alex Vance",
            "work_email": "alex@eightytwo.io",
            "founder_linkedin": "https://www.linkedin.com/in/alex-vance-82",
            "icp_score": 82,
        },
        http_get_fn=_empty_http,
        treg_fn=treg_82_default,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
    )
    assert "treg.people.phone.find" not in calls_82_default
    assert out_82["mobile_gate_blocked"] is True

    # Lead with ICP 85: Tier-1 mobile lookup IS allowed!
    calls_85: list[str] = []

    def treg_85(ep: str, **kw: Any) -> dict[str, Any]:
        calls_85.append(ep)
        if ep == "treg.people.phone.find":
            return {"output": {"phone": "+971501234567"}, "_treg": {"cost_usd": 0.01}}
        if ep == "hlrlookup.people.phone.validate":
            return {"results": [{"telephone_number_type": "MOBILE"}]}
        return {}

    out_85 = contact_waterfall.enrich_lead_contacts(
        {
            "id": "tier1_85",
            "company": "DubaiWhale",
            "project_url": "https://dubaiwhale.ae",
            "founder_name": "Zaid Al-Mansoor",
            "work_email": "zaid@dubaiwhale.ae",
            "founder_linkedin": "https://www.linkedin.com/in/zaid-dubaiwhale",
            "icp_score": 85,
        },
        cfg={"whales": {"mobile_enrich_min_icp": 85}},
        http_get_fn=_empty_http,
        treg_fn=treg_85,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
        waha_check_fn=lambda p: {"phone": p, "exists": True, "jid": f"{p.lstrip('+')}@c.us", "checked": True, "error": ""},
    )
    assert "treg.people.phone.find" in calls_85
    assert out_85["phone"] == "+971501234567"
    assert out_85["wa_verified"] is True
    assert out_85["whatsapp"] == "https://wa.me/971501234567"


# ---------------------------------------------------------------------------
# 5. WAHA Wiring in contact_waterfall: skip +1 US, verify non-US GCC/MENA/EU/UK
# ---------------------------------------------------------------------------


def test_waha_wiring_skips_us_and_verifies_non_us_phones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waha_calls: list[str] = []

    def spy_waha(phone: str) -> dict[str, Any]:
        waha_calls.append(phone)
        if phone == "+971509998877":
            return {"phone": phone, "exists": True, "jid": "971509998877@c.us", "checked": True, "error": ""}
        if phone == "+447700900321":
            return {"phone": phone, "exists": False, "jid": "", "checked": True, "error": ""}
        return {"phone": phone, "exists": None, "jid": "", "checked": False, "error": "waha_unreachable"}

    # 1) US +1 phone: unblocked by default for WAHA, and strictly skipped when CRMTG_BLOCK_US_COLD_WA=1
    monkeypatch.setenv("CRMTG_BLOCK_US_COLD_WA", "1")
    out_us = contact_waterfall.enrich_lead_contacts(
        {
            "id": "us_lead",
            "company": "USBrand",
            "project_url": "https://usbrand.com",
            "phone": "+14155550199",
            "icp_score": 90,
        },
        allow_paid_tier2=False,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: r,
        waha_check_fn=spy_waha,
    )
    assert waha_calls == []
    assert out_us["wa_skipped_us"] is True
    assert out_us["wa_verified"] is False
    assert not out_us.get("whatsapp")

    # With default WAHA mode (CRMTG_BLOCK_US_COLD_WA unset), +1 IS verified on WAHA when registered
    monkeypatch.delenv("CRMTG_BLOCK_US_COLD_WA", raising=False)
    out_us_open = contact_waterfall.enrich_lead_contacts(
        {
            "id": "us_lead_open",
            "company": "USBrand",
            "project_url": "https://usbrand.com",
            "phone": "+14155550199",
            "icp_score": 90,
        },
        allow_paid_tier2=False,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: r,
        waha_check_fn=lambda p: {"phone": p, "exists": True, "jid": "14155550199@c.us", "checked": True, "error": ""},
    )
    assert not out_us_open.get("wa_skipped_us")
    assert out_us_open["wa_verified"] is True
    assert out_us_open["whatsapp"] == "https://wa.me/14155550199"

    # 2) GCC +971 phone -> WAHA called, exists=True -> wa_verified=True + wa_jid + whatsapp URL
    out_gcc = contact_waterfall.enrich_lead_contacts(
        {
            "id": "gcc_lead",
            "company": "RiyadhGlow",
            "project_url": "https://riyadhglow.ae",
            "phone": "+971509998877",
            "icp_score": 90,
        },
        allow_paid_tier2=False,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: r,
        waha_check_fn=spy_waha,
    )
    assert "+971509998877" in waha_calls
    assert out_gcc["wa_verified"] is True
    assert out_gcc["wa_jid"] == "971509998877@c.us"
    assert out_gcc["whatsapp"] == "https://wa.me/971509998877"
    assert not out_gcc.get("wa_skipped_us")

    # 3) UK +44 phone not on WhatsApp -> wa_verified=False, wa_exists=False, no whatsapp URL
    out_uk_no_wa = contact_waterfall.enrich_lead_contacts(
        {
            "id": "uk_no_wa",
            "company": "LondonCo",
            "project_url": "https://londonco.co.uk",
            "phone": "+447700900321",
            "icp_score": 90,
        },
        allow_paid_tier2=False,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: r,
        waha_check_fn=spy_waha,
    )
    assert out_uk_no_wa["wa_verified"] is False
    assert out_uk_no_wa["wa_exists"] is False
    assert not out_uk_no_wa.get("whatsapp")

    # 4) EU +49 phone when WAHA unreachable -> fail-open, wa_verified=False, error recorded, no fake WA
    out_eu_down = contact_waterfall.enrich_lead_contacts(
        {
            "id": "eu_down",
            "company": "BerlinBrand",
            "project_url": "https://berlinbrand.de",
            "phone": "+491701234567",
            "icp_score": 90,
        },
        allow_paid_tier2=False,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: r,
        waha_check_fn=spy_waha,
    )
    assert out_eu_down["wa_verified"] is False
    assert out_eu_down["wa_check_error"] == "waha_unreachable"
    assert not out_eu_down.get("whatsapp")


# ---------------------------------------------------------------------------
# 6. Strict Private-DM-Only TG Guard (is_strict_verified_personal_tg)
# ---------------------------------------------------------------------------


def test_strict_verified_personal_tg_guard_rejects_channels_bots_guesses_and_missing() -> None:
    guard = contact_waterfall.is_strict_verified_personal_tg

    # Public channels & broadcast groups -> REJECTED
    ok, reason = guard("@fundingtraders", {"entity_type": "channel", "subscribers": 4200})
    assert ok is False and "channel" in reason

    ok, reason = guard("@PivexFundedOfficialCommunity", {"entity_type": "user", "verified": True})
    assert ok is False and reason == "non_personal_handle"

    ok, reason = guard("alpha_club", {"is_group": True, "megagroup": True})
    assert ok is False and reason == "broadcast_or_group"

    ok, reason = guard("https://t.me/s/some_channel", {"entity_type": "user", "verified": True})
    assert ok is False and reason == "non_private_invite_or_channel_url"

    ok, reason = guard("https://t.me/+AbCdEfGh", {"entity_type": "user", "verified": True})
    assert ok is False and reason == "non_private_invite_or_channel_url"

    ok, reason = guard("broadcast_news", {"tme_extra": "1 200 subscribers"})
    assert ok is False

    # Bots -> REJECTED
    ok, reason = guard("@SoftUGCHelperBot", {"entity_type": "user", "verified": True})
    assert ok is False and reason == "bot_handle"

    ok, reason = guard("founder_helper", {"is_bot": True})
    assert ok is False and reason == "bot_account"

    # Fake / scam / deleted -> REJECTED
    ok, reason = guard("scam_exec", {"entity_type": "user", "scam": True})
    assert ok is False and reason == "scam_or_fake_account"

    ok, reason = guard("ghost_exec", {"entity_type": "user", "deleted": True})
    assert ok is False and reason == "deleted_account"

    # Unverified guessed handle (@Nate_Herk) -> REJECTED
    ok, reason = guard(
        "@Nate_Herk",
        {"tg_handle_is_guessed": True, "tg_bridge_match": "founder_handle_confirmed", "kind": "user"},
    )
    assert ok is False and reason == "unverified_guessed_handle"

    # Missing / unverified handle (@ze_wang) -> REJECTED
    ok, reason = guard("@ze_wang", None)
    assert ok is False and reason == "missing_verification_meta"

    ok, reason = guard("@ze_wang", {})
    assert ok is False and reason == "missing_verification_meta"

    ok, reason = guard("@ze_wang", {"exists": False})
    assert ok is False and reason == "unverified_or_missing_handle"

    # Valid verified private personal human handles -> ACCEPTED
    ok, reason = guard(
        "@real_founder",
        {"entity_type": "user", "verified": True, "tg_handle_is_guessed": False},
    )
    assert (ok, reason) == (True, "ok")

    ok, reason = guard(
        "alex_calai",
        {"tg_bridge_match": "website_direct", "tg_handle_is_guessed": False},
    )
    assert (ok, reason) == (True, "ok")

    ok, reason = guard(
        "nate_verified_mtproto",
        {"tg_handle_is_guessed": True, "mtproto_verified": True, "entity_type": "user"},
    )
    assert (ok, reason) == (True, "ok")


def test_enrich_lead_contacts_strips_channels_bots_and_strict_mode_blocks_guesses() -> None:
    # 1) Channel handle on input or returned by bridge is ALWAYS stripped (even with strict_private_tg=False)
    out_chan = contact_waterfall.enrich_lead_contacts(
        {
            "id": "chan_lead",
            "company": "PivexFunded",
            "project_url": "https://pivexfunded.io",
            "username": "@PivexFundedOfficialCommunity",
            "icp_score": 88,
        },
        allow_paid_tier2=False,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: {**r, "username": "fundingtraders", "entity_type": "channel", "subscribers": 5000},
    )
    assert not out_chan.get("username")
    assert not out_chan.get("telegram_username")
    assert out_chan["tg_private_dm_verified"] is False

    # 2) strict_private_tg=True strips unverified guessed @Nate_Herk & missing @ze_wang
    out_nate = contact_waterfall.enrich_lead_contacts(
        {
            "id": "nate_scam_guess",
            "company": "HerkAI",
            "project_url": "https://herkai.io",
            "icp_score": 88,
        },
        allow_paid_tier2=False,
        strict_private_tg=True,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: {
            **r,
            "username": "Nate_Herk",
            "tg_handle_is_guessed": True,
            "tg_bridge_match": "founder_handle_confirmed",
        },
    )
    assert not out_nate.get("username")
    assert out_nate["tg_rejected_candidate"] == "Nate_Herk"
    assert out_nate["tg_private_dm_verified"] is False
    assert out_nate["tg_private_dm_reason"] == "unverified_guessed_handle"

    out_ze = contact_waterfall.enrich_lead_contacts(
        {
            "id": "ze_missing",
            "company": "ZeLabs",
            "project_url": "https://zelabs.io",
            "username": "ze_wang",
            "icp_score": 88,
        },
        allow_paid_tier2=False,
        strict_private_tg=True,
        http_get_fn=_empty_http,
        tg_bridge_fn=lambda r: r,
    )
    assert not out_ze.get("username")
    assert out_ze["tg_rejected_candidate"] == "ze_wang"
    assert out_ze["tg_private_dm_verified"] is False

    # 3) Explicit verified website TG passes strict_private_tg=True cleanly!
    out_ok = contact_waterfall.enrich_lead_contacts(
        {
            "id": "verified_founder",
            "company": "RealBrand",
            "project_url": "https://realbrand.io",
            "icp_score": 88,
        },
        allow_paid_tier2=False,
        strict_private_tg=True,
        http_get_fn=lambda url, **kw: SimpleNamespace(
            status_code=200,
            text='<a href="https://t.me/alex_realbrand">Founder TG</a>',
        ),
        tg_bridge_fn=lambda r: r,
    )
    assert out_ok["username"] == "alex_realbrand"
    assert out_ok["tg_private_dm_verified"] is True
    assert out_ok["tg_private_dm_reason"] == "ok"


# ---------------------------------------------------------------------------
# 7. Sacred Rules check on all owned Wave C files
# ---------------------------------------------------------------------------


def test_wave_c_waterfall_waha_sacred_rules() -> None:
    for rel in (
        "leadgen/waha_client.py",
        "leadgen/contact_waterfall.py",
        "deploy/waha/docker-compose.yml",
    ):
        src = (WORKTREE_ROOT / rel).read_text(encoding="utf-8")
        assert "creatoros" not in src.lower(), f"Sacred Rule 1 violation in {rel}"
        assert "PYTEST_CURRENT_TEST" not in src, f"Gate A violation in {rel}"
        assert 'sys.modules["pytest"]' not in src and "sys.modules['pytest']" not in src
