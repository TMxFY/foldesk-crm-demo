from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import time
from typing import Any
import urllib.error

import pytest
import requests


def _setup_crm_db(conn: sqlite3.Connection) -> None:
    from app.db import init_db

    init_db(conn)


def _clear_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "KIE_API_KEY",
        "KIE_AI_API",
        "KIE_API_URL",
        "KIE_BASE_URL",
        "KIE_LLM_MODEL",
        "LEADGEN_LLM_MODEL",
        "LLM_PROVIDER",
        "LLM_BASE_URL",
        "LLM_API_KEY",
        "RELAYFAST_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# 1. Kie.ai gateway routing (`KIE_API_KEY` & `KIE_AI_API`) + quota fail-fast
# ---------------------------------------------------------------------------


def test_kie_gateway_endpoint_urls_and_quota_fail_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    from leadgen import relay_route

    _clear_llm_env(monkeypatch)
    relay_route.reset(loaded=False)
    assert relay_route.has_llm_api_key() is False
    assert relay_route.is_kie_configured() is False

    # KIE_AI_API alone MUST NOT auto-activate Kie (RelayFast is unconditional default)
    monkeypatch.setenv("KIE_AI_API", "kie-test-secret-123")
    assert relay_route.is_kie_configured() is False
    assert relay_route.has_llm_api_key() is False

    # Opt-in LLM_PROVIDER=kie enables Kie.ai routing cleanly for backward compatibility
    monkeypatch.setenv("LLM_PROVIDER", "kie")
    assert relay_route.has_llm_api_key() is True
    assert relay_route.is_kie_configured() is True
    key, base = relay_route.endpoint()
    assert key == "kie-test-secret-123"
    assert base == "https://api.kie.ai/gemini-3-8-flash-openai/v1"
    assert (
        relay_route.completions_url("gemini-3-8-flash-openai")
        == "https://api.kie.ai/gemini-3-8-flash-openai/v1/chat/completions"
    )
    assert (
        relay_route.completions_url("gemini-4-neon-openai")
        == "https://api.kie.ai/gemini-4-neon-openai/v1/chat/completions"
    )
    assert relay_route.resolve_model("claude-sonnet-5") == "gemini-3-8-flash-openai"

    # chain() skips /models when Kie is explicitly active and starts with gemini-3-8-flash-openai
    seen_urls: list[str] = []

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def fake_urlopen(req: Any, context: Any = None, timeout: Any = None) -> _FakeResp:
        seen_urls.append(req.full_url)
        return _FakeResp({"choices": [{"message": {"content": "[{\"ok\": true}]"}}]})

    monkeypatch.setattr(relay_route.urllib.request, "urlopen", fake_urlopen)
    models = relay_route.chain()
    assert models[0] == "gemini-3-8-flash-openai"
    assert "gemini-4-neon-openai" in models
    assert seen_urls == []

    reply = relay_route.chat([{"role": "user", "content": "hi"}])
    assert reply == "[{\"ok\": true}]"
    assert seen_urls == ["https://api.kie.ai/gemini-3-8-flash-openai/v1/chat/completions"]

    # Billing / quota 403 / 402 / 400-credits must stop retries immediately
    assert (
        relay_route.note_failure(
            "claude-sonnet-5",
            403,
            '{"error":{"code":"insufficient_user_quota","message":"credit wallet quota insufficient"}}',
        )
        is False
    )
    assert relay_route.is_billing_or_quota_error(402, "") is True
    assert relay_route.is_billing_or_quota_error(400, "Credits insufficient : Please top up") is True
    assert relay_route.is_billing_or_quota_error(403, "Forbidden by Cloudflare") is False


def test_probe_llm_health_and_tg_llm_qualify_with_kie_ai_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from leadgen import relay_route, tg_llm_qualify

    _clear_llm_env(monkeypatch)
    relay_route.reset(loaded=False)
    monkeypatch.setenv("LLM_PROVIDER", "kie")
    monkeypatch.setenv("KIE_AI_API", "kie-ai-key-999")

    # 403 quota error -> probe_llm_health returns (False, ...)
    def fake_urlopen_403(req: Any, context: Any = None, timeout: Any = None) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            403,
            "Forbidden",
            {},
            io.BytesIO(b'{"error":{"code":"insufficient_user_quota","message":"balance: 0.0003"}}'),
        )

    monkeypatch.setattr(relay_route.urllib.request, "urlopen", fake_urlopen_403)
    ok, reason = relay_route.probe_llm_health()
    assert ok is False
    assert reason.startswith("llm_quota_or_auth:403:")

    # tg_llm_qualify.call_llm uses Kie URL and fails fast on 403 quota error
    posted: list[tuple[str, str, str]] = []

    def fake_requests_post(url: str, headers: dict[str, str] | None = None, json: dict[str, Any] | None = None, timeout: Any = None) -> Any:
        posted.append((url, (headers or {}).get("Authorization", ""), str((json or {}).get("model") or "")))
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b'{"choices":[{"message":{"content":"[{\\"is_lead\\": true, \\"icp_score\\": 88, \\"monetization\\": \\"ecom\\", \\"short_form_fit\\": true, \\"category\\": \\"E-com / D2C\\", \\"role\\": \\"Founder\\", \\"project\\": \\"Acme\\", \\"project_url\\": \\"https://acme.co\\", \\"what_they_do\\": \\"Skincare\\"}]"}}]}'
        return resp

    monkeypatch.setattr(tg_llm_qualify.requests, "post", fake_requests_post)
    res = tg_llm_qualify.call_llm(
        [{"name": "Alice", "company": "Acme", "bio": "Founder"}],
        "gemini-3-8-flash-openai",
    )
    assert len(res) == 1 and res[0]["icp_score"] == 88
    assert posted[0][0] == "https://api.kie.ai/gemini-3-8-flash-openai/v1/chat/completions"
    assert posted[0][1] == "Bearer kie-ai-key-999"


# ---------------------------------------------------------------------------
# 2. LLM Pre-Flight Health Gate + Apollo config gate + Waterfall Wall-Clock Cap
# ---------------------------------------------------------------------------


def test_replenish_llm_preflight_blocks_paid_treg_and_treg_apollo_disabled_by_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.leadgen_settings import get_leadgen_config, save_leadgen_config
    from leadgen import relay_route, vps_autonomous_replenish as repl

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("RELAYFAST_API_KEY", "rf-empty-wallet")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    relay_route.reset(loaded=False)

    db_path = tmp_path / "crm.db"
    alerts: list[str] = []
    apollo_called = False

    def fake_apollo(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal apollo_called
        apollo_called = True
        return {"collected": 0}

    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        _setup_crm_db(conn)
        cfg = get_leadgen_config(conn)
        cfg["enabled"] = True
        cfg["vacancies"]["enabled"] = False
        cfg["ru_experts"]["enabled"] = False
        cfg["b2b"]["tg_groups_new"] = []
        cfg["b2b"]["tg_groups_old"] = []
        cfg["b2b"]["limits"]["external_limit"] = 0
        for k in list(cfg["b2b"]["sources"].keys()):
            cfg["b2b"]["sources"][k] = k in ("treg_apollo", "meta_ads")
        cfg["treg_apollo"] = {"enabled": False, "max_per_run_limit": 10, "daily_budget_cap_usd": 0.5}
        save_leadgen_config(conn, cfg)

        # Case A: LLM pre-flight returns 403 quota error -> paid_allowed forced False!
        monkeypatch.setattr(repl, "push_discovered_now", lambda c, **kw: {"ingested": 0})
        monkeypatch.setattr(repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False})
        monkeypatch.setattr(repl, "validate_isolated_scraper_session", lambda c, s=None: None)
        monkeypatch.setattr(repl, "find_ro_scraper_sessions", lambda *a, **kw: [])

        orig_subprocess_run = subprocess.run
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "", ""),
        )
        res = repl.run_autonomous_replenish(
            conn,
            runner=None,
            max_waves=1,
            treg_apollo_collector_fn=fake_apollo,
            llm_preflight_fn=lambda: (False, "llm_quota_or_auth:403:insufficient_user_quota"),
            budget_treg_balance_fn=lambda: 20.0,
            budget_monid_balance_fn=lambda: 8.0,
            budget_notify_fn=lambda text: alerts.append(text) or True,
        )
        monkeypatch.setattr(subprocess, "run", orig_subprocess_run)

    assert res["ok"] is True
    assert res["budget_state"]["paid_allowed"] is False
    assert any(r.startswith("llm_preflight_blocked:") for r in res["reasons"])
    assert "disabled_by_config:treg_apollo" in res["reasons"]
    assert "budget_guard_skipped:meta_ad_leads" in res["reasons"]
    assert apollo_called is False
    assert len(alerts) == 1
    assert "LLM Pre-Flight STOP" in alerts[0]


def test_apollo_real_per_person_pricing_and_waterfall_wall_clock_cap(tmp_path: Path) -> None:
    from leadgen.treg_apollo_vein import (
        BULK_ENRICH_BATCH_SIZE,
        COST_BULK_ENRICH_BATCH_USD,
        COST_BULK_ENRICH_PER_PERSON_USD,
        DEFAULT_LIVE_RUN_SAFETY_CAP_USD,
    )
    from leadgen.vps_autonomous_replenish import run_contact_waterfall_with_budget

    assert COST_BULK_ENRICH_PER_PERSON_USD == 0.026
    assert BULK_ENRICH_BATCH_SIZE == 10
    assert COST_BULK_ENRICH_BATCH_USD == 0.26
    assert DEFAULT_LIVE_RUN_SAFETY_CAP_USD == 0.50

    seen_ids: list[str] = []

    def slow_enrich(row: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        seen_ids.append(str(row["id"]))
        time.sleep(0.05)
        out = dict(row)
        out["enriched"] = True
        return out

    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        _setup_crm_db(conn)
        rows = [{"id": f"r{i}", "company": f"Co{i}"} for i in range(4)]
        out_rows, _state = run_contact_waterfall_with_budget(
            conn,
            rows,
            enrich_fn=slow_enrich,
            treg_balance_fn=lambda: 10.0,
            monid_balance_fn=lambda: 8.0,
            max_wall_clock_sec=0.02,
        )

    assert len(out_rows) == 4
    assert len(seen_ids) < 4
    assert out_rows[0].get("enriched") is True
    assert "enriched" not in out_rows[-1]


# ---------------------------------------------------------------------------
# 3. Sub-1c Phone Bridge (blitzapi + quickenrich) below ICP 85
# ---------------------------------------------------------------------------


def test_sub_1c_phone_bridge_runs_below_icp_85_without_expensive_treg_phone() -> None:
    from leadgen import contact_waterfall

    called_eps: list[str] = []

    def mock_treg(ep: str, **kw: Any) -> dict[str, Any]:
        called_eps.append(ep)
        if ep == "contactout.people.phone.available":
            return {"status_code": 200, "profile": {"phone": False}}
        if ep == "crawl4ai.people.phone.find":
            return {}
        if ep == "blitzapi.people.phone.find":
            assert kw.get("method") == "POST"
            assert kw.get("data", {}).get("person_linkedin_url") == "https://www.linkedin.com/in/nina-d2c"
            return {}
        if ep == "quickenrich.people.phone.find":
            assert kw.get("query", {}).get("linkedin_url") == "https://www.linkedin.com/in/nina-d2c"
            return {
                "success": True,
                "data": {
                    "employee_phone": "+447911123456",
                    "employee_phone_type": "mobile",
                },
            }
        if ep == "hlrlookup.people.phone.validate":
            return {"status": "valid", "line_type": "MOBILE"}
        if ep in ("treg.people.phone.find", "contactout.people.contact.phone"):
            raise AssertionError(f"Expensive endpoint {ep} MUST NOT run for ICP 78")
        return {}

    recorded: list[dict[str, Any]] = []
    out = contact_waterfall.enrich_lead_contacts(
        {
            "id": "nina_78",
            "company": "GlowHaus",
            "project_url": "https://glowhaus.co.uk",
            "founder_name": "Nina Patel",
            "founder_linkedin": "https://www.linkedin.com/in/nina-d2c",
            "work_email": "nina@glowhaus.co.uk",
            "icp_score": 78,
        },
        http_get_fn=lambda *a, **kw: "",
        treg_fn=mock_treg,
        dm_finder_fn=lambda c, d: {},
        tg_bridge_fn=lambda r: r,
        cost_record_fn=lambda **kw: recorded.append(kw),
    )

    assert out["phone"] == "+447911123456"
    assert "blitzapi.people.phone.find" in called_eps
    assert "quickenrich.people.phone.find" in called_eps
    assert "treg.people.phone.find" not in called_eps
    assert any(ev["endpoint"] == "quickenrich.people.phone.find" and ev["cost_usd"] == 0.004834 for ev in recorded)


# ---------------------------------------------------------------------------
# 4. Backfill & Quarantine Rescue CLI (`backfill_email_to_messenger.py`)
# ---------------------------------------------------------------------------


def test_backfill_rescue_quarantine_and_phone_and_email_conversion(tmp_path: Path) -> None:
    from leadgen.backfill_email_to_messenger import (
        backfill_email_to_messenger,
        backfill_phones_to_tg,
        rescue_quarantined_leads,
    )

    # A) Quarantine rescue deduplicates & skips non-LLM errors
    qfile = tmp_path / "quarantined_unqualified.jsonl"
    out_file = tmp_path / "rescued.jsonl"
    qrows = [
        {
            "company": "SkincareBrand",
            "website": "https://skincarebrand.com",
            "email": "ceo@skincarebrand.com",
            "lead_source": "meta_ads",
            "quarantine_reason": "llm_batch_error:HTTPError",
            "qualified": False,
        },
        {
            "company": "SkincareBrand",
            "website": "https://skincarebrand.com",
            "email": "ceo@skincarebrand.com",
            "lead_source": "meta_ads",
            "quarantine_reason": "llm_batch_error:HTTPError",
            "qualified": False,
        },
        {
            "company": "RandomAgency",
            "lead_source": "tg_groups",
            "quarantine_reason": "typesafe_drop",
        },
    ]
    qfile.write_text("\n".join(json.dumps(r) for r in qrows) + "\n", encoding="utf-8")

    seen_in_qualify: list[dict[str, Any]] = []

    def fake_qualify(cands: list[dict[str, Any]], *, batch_size: int = 12, quarantine_out: Any = None) -> tuple[list[dict[str, Any]], int]:
        seen_in_qualify.extend(cands)
        return ([{**c, "qualified": True, "icp_score": 86} for c in cands], 0)

    res_q = rescue_quarantined_leads(qfile, output_path=out_file, qualify_fn=fake_qualify)
    assert res_q["ok"] is True
    assert res_q["candidates"] == 1
    assert res_q["rescued"] == 1
    assert len(seen_in_qualify) == 1
    assert "quarantine_reason" not in seen_in_qualify[0]
    assert out_file.is_file() and len(out_file.read_text(encoding="utf-8").splitlines()) == 1

    # B & C) phones_to_tg + email_to_messenger on real SQLite schema
    db_path = tmp_path / "crm.db"
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        _setup_crm_db(conn)
        conn.execute(
            """
            INSERT INTO leads (name, company, phone, username, email, status, lead_source, created_at, updated_at)
            VALUES ('Omar', 'ScentCo', '+971501234567', '', 'omar@scentco.ae', 'new', 'meta_ads', '2026-12-01T00:00:00', '2026-12-01T00:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO leads (name, company, company_domain, phone, username, email, manual_action_url, status, lead_source, created_at, updated_at)
            VALUES ('Elena Cruz', 'VibeApp', 'vibeapp.io', '', '', 'elena@vibeapp.io', 'https://www.linkedin.com/in/elena-cruz', 'new', 'treg_apollo', '2026-12-01T00:00:00', '2026-12-01T00:00:00')
            """
        )
        # Duplicate phone lead sharing telegram_user_id=9001 verifies IntegrityError safety
        conn.execute(
            """
            INSERT INTO leads (name, company, phone, username, email, status, lead_source, created_at, updated_at)
            VALUES ('Omar Dup', 'ScentCo', '+971501234567', '', 'omar2@scentco.ae', 'new', 'meta_ads', '2026-12-01T00:00:00', '2026-12-01T00:00:00')
            """
        )
        conn.commit()

        class _FakeUser:
            def __init__(self, uid: int, phone: str, username: str) -> None:
                self.id = uid
                self.phone = phone
                self.username = username

        class _FakeImportRes:
            def __init__(self, users: list[Any]) -> None:
                self.users = users

        async def fake_checker_client(req: Any) -> Any:
            if hasattr(req, "contacts"):
                users = []
                for c in req.contacts:
                    if "971501234567" in c.phone:
                        users.append(_FakeUser(9001, "971501234567", "omar_scent"))
                    elif "447700900123" in c.phone:
                        users.append(_FakeUser(9002, "447700900123", "elena_vibe"))
                return _FakeImportRes(users)
            return None

        # Dry-run first -> no DB mutation
        dry_ph = backfill_phones_to_tg(conn, apply=False, tg_checker_client=fake_checker_client)
        assert dry_ph["tg_matched"] == 2
        assert conn.execute("SELECT username FROM leads WHERE id = 1").fetchone()[0] == ""

        # Apply -> updates both leads' usernames without crashing on telegram_user_id unique index
        app_ph = backfill_phones_to_tg(conn, apply=True, tg_checker_client=fake_checker_client)
        assert app_ph["tg_matched"] == 2
        row1 = conn.execute("SELECT username, telegram_user_id FROM leads WHERE id = 1").fetchone()
        row3 = conn.execute("SELECT username, telegram_user_id FROM leads WHERE id = 3").fetchone()
        assert row1[0] == "omar_scent"
        assert row3[0] == "omar_scent"
        assert sum(1 for r in (row1, row3) if r[1] == 9001) == 1

        # Email-only lead -> landline rejected by 3-tuple HLR, blitzapi mobile accepted -> TG resolves @elena_vibe + uid=9002
        def mock_treg_phone(ep: str, **kw: Any) -> tuple[int, dict[str, Any], float]:
            if ep == "crawl4ai.people.phone.find":
                return 200, {"phone": "+441134960000"}, 0.00095
            if ep == "blitzapi.people.phone.find":
                return 200, {"found": True, "phone": "+447700900123"}, 0.001
            if ep == "hlrlookup.people.phone.validate":
                tel = str((kw.get("data") or {}).get("telephone_number") or "")
                if tel == "441134960000":
                    return 200, {"status": "valid", "line_type": "LANDLINE"}, 0.0
                return 200, {"status": "valid", "line_type": "MOBILE"}, 0.0
            return 200, {}, 0.0

        res_em = backfill_email_to_messenger(
            conn,
            apply=True,
            allow_paid=True,
            max_usd=0.05,
            treg_fn=mock_treg_phone,
            http_get_fn=lambda *a, **kw: "",
            bridge_fn=lambda *a, **kw: {},
            tg_checker_client=fake_checker_client,
        )
        assert res_em["paid_phone_hits"] == 1
        assert res_em["tg_via_phone_hits"] == 1
        assert round(res_em["spent_usd"], 6) == 0.00195
        row2 = conn.execute("SELECT phone, username, telegram_user_id FROM leads WHERE id = 2").fetchone()
        assert row2[0] == "+447700900123"
        assert row2[1] == "elena_vibe"
        assert row2[2] == 9002

        # Stage A website scrape actually receives site_url: str and resolves TG handle at $0
        conn.execute(
            """
            INSERT INTO leads (name, company, company_domain, phone, username, email, status, lead_source, created_at, updated_at)
            VALUES ('Ann Site', 'AcmeIO', 'acme.invalid', '', '', 'ann@acme.invalid', 'new', 'meta_ads', '2026-12-01T00:00:00', '2026-12-01T00:00:00')
            """
        )
        conn.commit()
        fetched_urls: list[str] = []

        def fake_site_get(url: str, **_kw: Any) -> str:
            fetched_urls.append(url)
            if "acme.invalid" in url:
                return '<html><body>Contact: <a href="https://t.me/ann_acme">TG</a></body></html>'
            return ""

        res_stage_a = backfill_email_to_messenger(
            conn,
            apply=True,
            allow_paid=False,
            http_get_fn=fake_site_get,
            bridge_fn=lambda *a, **kw: {},
        )
        assert any("acme.invalid" in u for u in fetched_urls)
        assert res_stage_a["free_site_or_bridge_hits"] == 1
        row4 = conn.execute("SELECT username FROM leads WHERE id = 4").fetchone()
        assert row4[0] == "ann_acme"


def test_real_rescue_tuple_and_legacy_llm_base_url_and_http200_error_envelopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from leadgen import followup_agent, ofm_and_groups, outreach_copy, relay_route, tg_llm_qualify, yc_ph_leads
    from leadgen.backfill_email_to_messenger import rescue_quarantined_leads

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "kie")
    monkeypatch.setenv("KIE_AI_API", "kie-secret-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://relay.fast/v1")
    relay_route.reset(loaded=False)

    # 1. With explicit LLM_PROVIDER=kie, leftover LLM_BASE_URL=relay.fast MUST NOT hijack Kie.ai key
    key, base = relay_route.endpoint()
    assert key == "kie-secret-key"
    assert base.startswith("https://api.kie.ai/gemini-3-8-flash-openai/v1")
    assert "claude-sonnet-5" not in relay_route.KIE_FALLBACKS

    called_urls_auth: list[tuple[str, str]] = []

    class _MockResp:
        def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
            self._payload = payload
            self.status_code = status_code
            self.text = json.dumps(payload)

        def read(self) -> bytes:
            return self.text.encode("utf-8")

        def json(self) -> dict[str, Any]:
            return self._payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

        def __enter__(self) -> "_MockResp":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

    def fake_urlopen_200_quota(req: Any, **_kw: Any) -> _MockResp:
        hdrs = {k.lower(): v for k, v in req.header_items()}
        called_urls_auth.append((req.full_url, hdrs.get("authorization", "")))
        return _MockResp({"code": 402, "msg": "insufficient credit wallet quota", "data": None})

    def fake_requests_post_200_quota(url: str, **kw: Any) -> _MockResp:
        hdrs = kw.get("headers") or {}
        called_urls_auth.append((url, hdrs.get("Authorization", "")))
        return _MockResp({"code": 402, "msg": "insufficient credit wallet quota", "data": None})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen_200_quota)
    monkeypatch.setattr("requests.post", fake_requests_post_200_quota)

    # 2. HTTP-200 code=402 stops on 1 call without KeyError or multi-model retry waste
    with pytest.raises(relay_route.GatewayResponseError):
        relay_route.chat([{"role": "user", "content": "hi"}])
    assert len(called_urls_auth) == 1
    assert called_urls_auth[0] == ("https://api.kie.ai/gemini-3-8-flash-openai/v1/chat/completions", "Bearer kie-secret-key")

    called_urls_auth.clear()
    assert followup_agent._post_relay_json("sys", [{"id": 1, "name": "A"}]) == []
    assert len(called_urls_auth) == 1 and called_urls_auth[0][0].startswith("https://api.kie.ai/")

    called_urls_auth.clear()
    with pytest.raises(relay_route.GatewayResponseError):
        yc_ph_leads.llm_chat([{"role": "user", "content": "hi"}])
    assert len(called_urls_auth) == 1 and called_urls_auth[0][0].startswith("https://api.kie.ai/")

    called_urls_auth.clear()
    with pytest.raises(relay_route.GatewayResponseError):
        outreach_copy._post_chat_completions(
            system_prompt="sys", user_items=[{"i": 0}], model="claude-sonnet-5", timeout=10
        )
    assert len(called_urls_auth) == 1 and called_urls_auth[0][0].startswith("https://api.kie.ai/")

    called_urls_auth.clear()
    passthrough = ofm_and_groups.refine_ofm_buyers_with_llm([{"name": "A", "ofm_tier": "agency_owner"}])
    assert len(passthrough) == 1
    assert len(called_urls_auth) == 1
    assert called_urls_auth[0] == ("https://api.kie.ai/gemini-3-8-flash-openai/v1/chat/completions", "Bearer kie-secret-key")

    # 3. Real tg_llm_qualify.qualify_loaded() 2-tuple unpacking inside rescue_quarantined_leads
    monkeypatch.setenv("TYPESAFE_ENABLED", "0")
    qfile = tmp_path / "q.jsonl"
    out_file = tmp_path / "rescued_real.jsonl"
    qfile.write_text(
        json.dumps(
            {
                "id": "q1",
                "name": "Alice Founder",
                "company": "GlowApp",
                "website": "https://glowapp.io",
                "bio": "D2C skincare ecommerce brand running paid Meta video ads daily",
                "email": "ceo@glowapp.io",
                "lead_source": "meta_ads",
                "quarantine_reason": "llm_batch_error:HTTPError",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "requests.post",
        lambda url, **_kw: _MockResp(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                [
                                    {
                                        "is_lead": True,
                                        "category": "E-com / D2C",
                                        "icp_score": 88,
                                        "role": "founder",
                                        "what_they_do": "Skincare D2C skincare ecommerce brand",
                                        "project_url": "https://glowapp.io",
                                    }
                                ]
                            )
                        }
                    }
                ]
            }
        ),
    )
    res_real = rescue_quarantined_leads(qfile, output_path=out_file, qualify_fn=None)
    assert res_real["ok"] is True
    assert res_real["rescued"] == 1
    written = [json.loads(ln) for ln in out_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(written) == 1 and written[0]["company"] == "GlowApp"


# ---------------------------------------------------------------------------
# 5. RelayFast Default + Dynamic Full-Catalog Fallback + Health Blind Spot + Dedup
# ---------------------------------------------------------------------------


def test_relayfast_default_and_full_live_catalog_fallback_filtering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from leadgen import relay_route

    _clear_llm_env(monkeypatch)
    # Leftover Kie env vars MUST be ignored in favor of RelayFast
    monkeypatch.setenv("KIE_AI_API", "kie-ignored-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.kie.ai/gemini-3-8-flash-openai/v1")
    monkeypatch.setenv("RELAYFAST_API_KEY", "rf-live-key-123")
    relay_route.reset(loaded=False)

    assert relay_route.is_kie_configured() is False
    assert relay_route.has_llm_api_key() is True
    key, base = relay_route.endpoint()
    assert key == "rf-live-key-123"
    assert base == "https://relay.fast/v1"
    assert relay_route.completions_url("claude-sonnet-5") == "https://relay.fast/v1/chat/completions"

    seen_catalog_urls: list[str] = []

    class _CatResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def __enter__(self) -> _CatResp:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    live_ids = [
        "claude-sonnet-5",
        "claude-haiku-5-5",
        "gemini-3.8-flash",
        "gpt-6.2-sol",
        "deepseek-v4.1-flash",
        "qwen3.8-flash",
        "grok-4.7",
        "glm-5.3-flash",
        "future-llm-9-turbo",
        # Non-chat / media models that MUST be excluded
        "seedance-2.0-fast",
        "gpt-image-2.6-flare",
        "grok-voice",
        "claude-fable-5",
        "gemini-nano-banana-2.1",
        "veo-3.1-lite",
        "deepseek-v4.1-flash-abliterated",
        "deepseek-v4-flash-vision-exp",
        "gemini-omni-1.2-flash",
        "qwen3.8-omni-flash",
        "minimax-h3-768p",
    ]

    def fake_urlopen(req: Any, context: Any = None, timeout: Any = None) -> _CatResp:
        seen_catalog_urls.append(req.full_url)
        return _CatResp({"data": [{"id": mid} for mid in live_ids]})

    monkeypatch.setattr(relay_route.urllib.request, "urlopen", fake_urlopen)
    models = relay_route.chain()
    assert seen_catalog_urls == ["https://relay.fast/v1/models"]
    # Curated order preserved first, dynamic text-chat tail appended, media models filtered out
    assert models[:8] == [
        "claude-sonnet-5",
        "claude-haiku-5-5",
        "gemini-3.8-flash",
        "gpt-6.2-sol",
        "deepseek-v4.1-flash",
        "qwen3.8-flash",
        "grok-4.7",
        "glm-5.3-flash",
    ]
    assert "future-llm-9-turbo" in models
    for banned in (
        "seedance-2.0-fast",
        "gpt-image-2.6-flare",
        "grok-voice",
        "claude-fable-5",
        "gemini-nano-banana-2.1",
        "veo-3.1-lite",
        "deepseek-v4.1-flash-abliterated",
        "deepseek-v4-flash-vision-exp",
        "gemini-omni-1.2-flash",
        "qwen3.8-omni-flash",
        "minimax-h3-768p",
    ):
        assert banned not in models


def test_all_llm_callers_walk_full_relayfast_fallback_and_fail_fast_on_402(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client
    from leadgen import followup_agent, job_monitor, ofm_and_groups, outreach_copy, relay_route, tg_llm_qualify, yc_ph_leads

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("RELAYFAST_API_KEY", "rf-fallback-key")
    monkeypatch.setenv("TYPESAFE_ENABLED", "0")

    class _Resp:
        def __init__(self, payload: Any, status_code: int = 200) -> None:
            self._payload = payload
            self.status_code = status_code
            self.text = json.dumps(payload) if not isinstance(payload, str) else payload

        def read(self) -> bytes:
            return self.text.encode("utf-8")

        def json(self) -> Any:
            if isinstance(self._payload, str):
                raise json.JSONDecodeError("bad", self._payload, 0)
            return self._payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

    ladder = ["m1", "m2", "m3", "m4", "m5"]

    def _run_sequence(caller_kind: str) -> list[str]:
        tried: list[str] = []
        relay_route.reset(set(ladder), loaded=True)
        monkeypatch.setattr(relay_route, "chain", lambda preferred_model=None: list(ladder))
        monkeypatch.setattr(ofm_and_groups, "_llm_model_chain", lambda: list(ladder))
        monkeypatch.setattr(tg_llm_qualify, "chain", lambda: list(ladder))
        monkeypatch.setattr(followup_agent, "chain", lambda: list(ladder))
        monkeypatch.setattr(yc_ph_leads, "chain", lambda: list(ladder))

        def handle_model(model: str, url: str) -> _Resp:
            assert url == "https://relay.fast/v1/chat/completions"
            tried.append(model)
            if model == "m1":
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b'{"error":"model not found"}'))
            if model == "m2":
                raise urllib.error.HTTPError(url, 503, "Unavailable", {}, io.BytesIO(b"upstream overloaded"))
            if model == "m3":
                if caller_kind in ("chat", "outreach_copy", "job_monitor"):
                    raise http.client.RemoteDisconnected("Remote end closed connection without response")
                if caller_kind == "probe":
                    raise TimeoutError("model m3 timed out")
                return _Resp({"choices": [{"message": {"content": "not json at all"}}]})
            if caller_kind in ("chat", "job_monitor"):
                return _Resp({"choices": [{"message": {"content": f"{caller_kind}-ok-m4"}}]})
            if caller_kind == "probe":
                return _Resp({"choices": [{"message": {"content": "ok"}}]})
            if caller_kind == "outreach_copy":
                return _Resp({"choices": [{"message": {"content": json.dumps([{"i": 0, "pain": "p", "pitch": "SoftUGC 183.5M", "audience": "founders"}])}}]})
            return _Resp({"choices": [{"message": {"content": json.dumps([{"index": 0, "is_buyer": True, "ofm_tier": "traffic_buyer", "icp_score": 93}])}}]})

        def fake_urlopen(req: Any, **_kw: Any) -> _Resp:
            body = json.loads(req.data.decode("utf-8"))
            return handle_model(str(body.get("model") or ""), req.full_url)

        def fake_req_post(url: str, **kw: Any) -> _Resp:
            body = kw.get("json") or {}
            model = str(body.get("model") or "")
            tried.append(model)
            if model == "m1":
                return _Resp({"error": "model not found"}, status_code=404)
            if model == "m2":
                return _Resp("upstream overloaded", status_code=503)
            if model == "m3":
                if caller_kind == "yc_ph_leads":
                    return _Resp("<html>502 Bad Gateway</html>", status_code=200)
                return _Resp({"choices": [{"message": {"content": "not json"}}]}, status_code=200)
            if caller_kind == "followup_agent":
                return _Resp({"choices": [{"message": {"content": json.dumps([{"i": 0, "followup_1": "f1", "followup_2": "f2"}])}}]}, status_code=200)
            if caller_kind == "yc_ph_leads":
                return _Resp({"choices": [{"message": {"content": "yc-ok-m4"}}]}, status_code=200)
            return _Resp(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    [
                                        {
                                            "is_lead": True,
                                            "icp_score": 89,
                                            "monetization": "subscription",
                                            "short_form_fit": True,
                                            "category": "SaaS / AI app",
                                            "role": "Founder",
                                            "project": "Acme",
                                            "project_url": "https://acme.io",
                                            "what_they_do": "AI SaaS app",
                                        }
                                    ]
                                )
                            }
                        }
                    ]
                },
                status_code=200,
            )

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(tg_llm_qualify.requests, "post", fake_req_post)
        monkeypatch.setattr(followup_agent.requests, "post", fake_req_post)
        monkeypatch.setattr(yc_ph_leads.requests, "post", fake_req_post)

        if caller_kind == "chat":
            assert relay_route.chat([{"role": "user", "content": "hi"}]) == "chat-ok-m4"
        elif caller_kind == "job_monitor":
            assert job_monitor.ask_llm("hi") == "job_monitor-ok-m4"
        elif caller_kind == "probe":
            ok, reason = relay_route.probe_llm_health()
            assert ok is True and reason == "ok:m4"
        elif caller_kind == "outreach_copy":
            res = outreach_copy._post_chat_completions(
                system_prompt="sys", user_items=[{"i": 0}], model="m1", timeout=10
            )
            assert len(res) == 1 and res[0]["i"] == 0
        elif caller_kind == "ofm":
            res = ofm_and_groups.refine_ofm_buyers_with_llm(
                [{"name": "Alice", "username": "alice_ofm", "ofm_tier": "agency_owner"}]
            )
            assert len(res) == 1 and res[0]["icp_score"] == 93
        elif caller_kind == "followup_agent":
            res = followup_agent._post_relay_json("sys", [{"i": 0, "name": "Acme"}])
            assert len(res) == 1 and res[0]["followup_1"] == "f1"
        elif caller_kind == "yc_ph_leads":
            assert yc_ph_leads.llm_chat([{"role": "user", "content": "hi"}]) == "yc-ok-m4"
        elif caller_kind == "tg_llm_qualify":
            res = tg_llm_qualify.call_llm_retry([{"name": "Bob", "company": "Acme", "bio": "Founder"}])
            assert len(res) == 1 and res[0]["icp_score"] == 89
        return tried

    for kind in ("chat", "job_monitor", "probe", "outreach_copy", "ofm", "followup_agent", "yc_ph_leads", "tg_llm_qualify"):
        assert _run_sequence(kind) == ["m1", "m2", "m3", "m4"], f"{kind} did not walk full fallback chain"

    # Fail-fast on HTTP-200 OpenAI-style {"error": {"code": 402, "message": "Credits insufficient"}} across ALL callers
    openai_402 = {"error": {"code": 402, "message": "Credits insufficient : Please top up"}}
    calls_402: list[str] = []
    opencode_called = False

    def _boom_opencode(*_a: Any, **_kw: Any) -> str:
        nonlocal opencode_called
        opencode_called = True
        raise AssertionError("_opencode_ask MUST NOT be called when RelayFast returns 402")

    def fake_urlopen_openai_402(req: Any, **_kw: Any) -> _Resp:
        calls_402.append(req.full_url)
        return _Resp(openai_402, status_code=200)

    def fake_req_openai_402(url: str, **_kw: Any) -> _Resp:
        calls_402.append(url)
        return _Resp(openai_402, status_code=200)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen_openai_402)
    monkeypatch.setattr(tg_llm_qualify.requests, "post", fake_req_openai_402)
    monkeypatch.setattr(followup_agent.requests, "post", fake_req_openai_402)
    monkeypatch.setattr(yc_ph_leads.requests, "post", fake_req_openai_402)
    monkeypatch.setattr(job_monitor, "_opencode_ask", _boom_opencode)

    relay_route.reset(set(ladder), loaded=True)
    monkeypatch.setattr(relay_route, "chain", lambda preferred_model=None: list(ladder))
    monkeypatch.setattr(ofm_and_groups, "_llm_model_chain", lambda: list(ladder))
    monkeypatch.setattr(tg_llm_qualify, "chain", lambda: list(ladder))
    monkeypatch.setattr(followup_agent, "chain", lambda: list(ladder))
    monkeypatch.setattr(yc_ph_leads, "chain", lambda: list(ladder))

    calls_402.clear()
    ok_402, reason_402 = relay_route.probe_llm_health()
    assert ok_402 is False and reason_402.startswith("llm_quota_or_auth:402:") and len(calls_402) == 1

    for fn_call in (
        lambda: relay_route.chat([{"role": "user", "content": "hi"}]),
        lambda: job_monitor.ask_llm("hi"),
        lambda: outreach_copy._post_chat_completions(system_prompt="sys", user_items=[{"i": 0}], model="m1", timeout=10),
        lambda: tg_llm_qualify.call_llm_retry([{"name": "Bob", "company": "Acme", "bio": "Founder"}]),
        lambda: yc_ph_leads.llm_chat([{"role": "user", "content": "hi"}]),
    ):
        calls_402.clear()
        with pytest.raises(Exception):
            fn_call()
        assert len(calls_402) == 1, f"Caller did not fail fast in 1 call: {calls_402}"
    assert opencode_called is False

    calls_402.clear()
    ofm_res = ofm_and_groups.refine_ofm_buyers_with_llm(
        [{"name": "Alice", "ofm_tier": "agency_owner"}, *[{"name": f"B{i}", "ofm_tier": "agency_owner"} for i in range(14)]]
    )
    assert len(ofm_res) == 15 and len(calls_402) == 1

    calls_402.clear()
    assert followup_agent._post_relay_json("sys", [{"i": 0, "name": "Acme"}]) == []
    assert len(calls_402) == 1

    # Standard OpenAI string-code quota error (type=insufficient_quota, code=insufficient_user_quota)
    # MUST fail fast in 1 call without opencode/kimi-k3 fallback
    openai_str_quota = {
        "error": {
            "message": "You exceeded your current quota, please check your plan and billing details.",
            "type": "insufficient_quota",
            "code": "insufficient_user_quota",
        }
    }
    monkeypatch.setattr("urllib.request.urlopen", lambda req, **_kw: (calls_402.append(req.full_url) or _Resp(openai_str_quota, 200)))
    calls_402.clear()
    ok_q, reason_q = relay_route.probe_llm_health()
    assert ok_q is False and reason_q.startswith("llm_quota_or_auth:402:") and len(calls_402) == 1
    calls_402.clear()
    with pytest.raises(relay_route.GatewayResponseError):
        job_monitor.ask_llm("hi")
    assert len(calls_402) == 1 and opencode_called is False

    # _ensure_catalog() retries after transient /models failure AND survives non-dict /models payload
    relay_route.reset(None, loaded=False)
    monkeypatch.undo()
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("RELAYFAST_API_KEY", "rf-catalog-retry")
    cat_attempts = 0

    def fake_urlopen_cat_retry(req: Any, **_kw: Any) -> _Resp:
        nonlocal cat_attempts
        cat_attempts += 1
        if cat_attempts == 1:
            raise http.client.RemoteDisconnected("transient catalog disconnect")
        if cat_attempts == 2:
            return _Resp(["not-a-dict"])
        return _Resp({"data": [{"id": "claude-sonnet-5"}, {"id": "future-llm-9-turbo"}]})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen_cat_retry)
    first_chain = relay_route.chain()
    assert "future-llm-9-turbo" not in first_chain
    second_chain = relay_route.chain()
    assert "future-llm-9-turbo" not in second_chain
    third_chain = relay_route.chain()
    assert "future-llm-9-turbo" in third_chain
    assert cat_attempts == 3

    # Exhausting all tried models with 503 returns (False, "llm_all_models_failed:...")
    relay_route.reset(set(ladder), loaded=True)
    monkeypatch.setattr(relay_route, "chain", lambda preferred_model=None: list(ladder))
    calls_503: list[str] = []

    def fake_urlopen_503(req: Any, **_kw: Any) -> Any:
        body = json.loads(req.data.decode("utf-8"))
        calls_503.append(str(body.get("model") or ""))
        raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b"down"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen_503)
    ok_503, reason_503 = relay_route.probe_llm_health(max_models=4)
    assert ok_503 is False
    assert reason_503.startswith("llm_all_models_failed:")
    assert calls_503 == ["m1", "m2", "m3", "m4"]


def test_audit_server_leadgen_readiness_detects_llm_quota_block_after_replenish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    from datetime import datetime, timezone
    from app.hygiene import audit_server_leadgen_readiness
    from app.leadgen_settings import get_leadgen_config, save_leadgen_config
    from leadgen import budget_guard, relay_route, vps_autonomous_replenish as repl

    _clear_llm_env(monkeypatch)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("RELAYFAST_API_KEY", "rf-empty-wallet")
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    relay_route.reset(loaded=False)

    # Create valid isolated MTProto session + fake treg CLI
    sess_path = tmp_path / "scraper" / "signals_ro.session"
    sess_path.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(str(sess_path))) as sconn:
        sconn.execute("CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, server_address TEXT, port INTEGER, auth_key BLOB)")
        sconn.execute("INSERT INTO sessions VALUES (2, '149.154.167.51', 443, ?)", (b"\x5a" * 256,))
        sconn.commit()
    monkeypatch.setenv("SCRAPER_TG_SESSION", str(sess_path))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_treg = bin_dir / "treg"
    fake_treg.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_treg.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("TREG_API_KEY", "treg-ok")

    db_path = tmp_path / "crm.db"
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        _setup_crm_db(conn)
        cfg = get_leadgen_config(conn)
        cfg["enabled"] = True
        cfg["vacancies"]["enabled"] = False
        cfg["ru_experts"]["enabled"] = False
        cfg["b2b"]["tg_groups_new"] = []
        cfg["b2b"]["tg_groups_old"] = []
        cfg["b2b"]["limits"]["external_limit"] = 0
        for k in list(cfg["b2b"]["sources"].keys()):
            cfg["b2b"]["sources"][k] = k in ("meta_ads",)
        save_leadgen_config(conn, cfg)

        monkeypatch.setattr(repl, "push_discovered_now", lambda c, **kw: {"ingested": 0})
        monkeypatch.setattr(repl, "emit_leadgen_daily_digest", lambda *a, **kw: {"daily_sent": False})
        monkeypatch.setattr(repl, "find_ro_scraper_sessions", lambda *a, **kw: [])
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "", ""),
        )
        res = repl.run_autonomous_replenish(
            conn,
            runner=None,
            max_waves=1,
            llm_preflight_fn=lambda: (False, "llm_quota_or_auth:402:Credits insufficient"),
            budget_treg_balance_fn=lambda: 15.0,
            budget_monid_balance_fn=lambda: 8.0,
            budget_notify_fn=lambda _t: True,
        )
        assert res["budget_state"]["paid_allowed"] is False

        # Dedicated leadgen_llm_health_state + real last_run_summary.json written
        llm_row = conn.execute("SELECT value FROM kv_settings WHERE key = 'leadgen_llm_health_state'").fetchone()
        assert llm_row is not None
        assert json.loads(llm_row["value"])["ok"] is False

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        (state_dir / "last_run_summary.json").write_text(
            json.dumps(
                {
                    "timestamp": now_iso,
                    "budget_state": {"paid_allowed": False, "stop_reason": "llm_quota_or_auth:402:Credits insufficient"},
                    "reasons": ["llm_preflight_blocked:llm_quota_or_auth:402:Credits insufficient"],
                }
            ),
            encoding="utf-8",
        )

        # Subsequent Treg/Monid check overwriting budget_guard_last_state MUST NOT erase LLM quota failure!
        budget_guard.check_balances_and_alert(
            conn,
            treg_balance_fn=lambda: 15.0,
            monid_balance_fn=lambda: 8.0,
            notify_fn=lambda _t: True,
        )

        readiness = audit_server_leadgen_readiness(conn, enforce_vps_checks=True)
        assert readiness["ok"] is False
        assert readiness["llm_quota_ready"] is False
        assert "llm_quota_or_auth" in readiness["missing_components"]
        assert readiness["llm_stop_reason"].startswith("llm_quota_or_auth:402:")

        # Next replenish run where LLM preflight succeeds heals readiness immediately even with stale summary on disk
        res2 = repl.run_autonomous_replenish(
            conn,
            runner=None,
            max_waves=1,
            llm_preflight_fn=lambda: (True, "ok:claude-sonnet-5"),
            budget_treg_balance_fn=lambda: 15.0,
            budget_monid_balance_fn=lambda: 8.0,
            budget_notify_fn=lambda _t: True,
        )
        assert res2["budget_state"]["paid_allowed"] is True
        recovered = audit_server_leadgen_readiness(conn, enforce_vps_checks=True)
        assert recovered["ok"] is True
        assert recovered["llm_quota_ready"] is True
        assert "llm_quota_or_auth" not in recovered["missing_components"]
        assert recovered["llm_stop_reason"] == ""
        shutil.rmtree(state_dir, ignore_errors=True)


def test_linkedin_jobs_and_vacancy_assisted_company_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.mcp_server import call_mcp_tool_handler
    from leadgen import linkedin_jobs as lj
    from leadgen import vps_autonomous_replenish as repl

    # 1. linkedin_jobs.collect deduplicates cards sharing company (whitespace/case) and backfills domain/links
    calls = 0

    def fake_call(_ep: str, *, method=None, data=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "rows": [
                    {
                        "job_id": "dlr-1",
                        "title": "UGC Creator",
                        "company": "DLR Group",
                        "location": "New York, NY",
                        "url": "https://www.linkedin.com/jobs/view/9001",
                    },
                    {
                        "job_id": "dlr-2",
                        "title": "Performance Creative",
                        "company": "  dlr   group ",
                        "location": "Austin, TX",
                        "url": "https://www.linkedin.com/jobs/view/9002",
                        "email": "jobs@dlrgroup.com",
                    },
                ]
            }
        if calls == 2:
            return {
                "rows": [
                    {
                        "job_id": "dlr-3",
                        "title": "Creative Strategist",
                        "company": "DLR Group",
                        "location": "Remote US",
                        "url": "https://www.linkedin.com/jobs/view/9003",
                    }
                ]
            }
        return {"rows": []}

    collected = lj.collect(call=fake_call)
    assert len(collected) == 1
    assert collected[0]["company"] == "DLR Group"
    assert collected[0]["company_domain"] == "dlrgroup.com"
    assert collected[0]["project_url"] == "https://dlrgroup.com"
    assert "https://www.linkedin.com/jobs/view/9002" in collected[0]["links"]
    assert "https://www.linkedin.com/jobs/view/9003" in collected[0]["links"]

    # 2. DB ingestion deduplicates ASCII, Cyrillic, and MCP vacancy_assisted by real company,
    #    while preserving separate anonymous freelance gigs (company="kwork")!
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    with contextlib.closing(sqlite3.connect(str(tmp_path / "crm.db"))) as conn:
        conn.row_factory = sqlite3.Row
        _setup_crm_db(conn)
        res1 = repl.ingest_v2_routed_leads(
            conn,
            [
                {
                    "name": "Linqia",
                    "company": "Linqia",
                    "segment": "vacancy_assisted",
                    "language": "en",
                    "source": "linkedin_jobs",
                    "manual_action_url": "https://www.linkedin.com/jobs/view/7001",
                    "manual_draft_text": "Hey Linqia team",
                },
                {
                    "name": "Linqia",
                    "company": "  linqia  ",
                    "segment": "vacancy_assisted",
                    "language": "en",
                    "source": "linkedin_jobs",
                    "manual_action_url": "https://www.linkedin.com/jobs/view/7002",
                    "email": "talent@linqia.com",
                    "company_domain": "linqia.com",
                    "manual_draft_text": "Second card",
                },
                {
                    "name": "HR",
                    "company": "ООО Ромашка",
                    "segment": "vacancy_assisted",
                    "language": "ru",
                    "source": "hh_ru",
                    "manual_action_url": "https://hh.ru/vacancy/101",
                    "manual_draft_text": "Привет",
                },
                {
                    "name": "HR 2",
                    "company": "ооо  ромашка",
                    "segment": "vacancy_assisted",
                    "language": "ru",
                    "source": "hh_ru",
                    "manual_action_url": "https://hh.ru/vacancy/102",
                    "email": "hr@romashka.ru",
                    "manual_draft_text": "Привет 2",
                },
                {
                    "name": "Нужен монтажёр",
                    "company": "kwork",
                    "segment": "vacancy_assisted",
                    "language": "ru",
                    "source": "kwork",
                    "manual_action_url": "https://kwork.ru/projects/111",
                    "manual_draft_text": "Кворк 1",
                },
                {
                    "name": "Нужен UGC креатор",
                    "company": "kwork",
                    "segment": "vacancy_assisted",
                    "language": "ru",
                    "source": "kwork",
                    "manual_action_url": "https://kwork.ru/projects/222",
                    "manual_draft_text": "Кворк 2",
                },
            ],
            auto_push=False,
        )
        # 1 Linqia + 1 ООО Ромашка + 2 separate Kwork gigs = 4
        assert res1["vacancy_assisted_ingested"] == 4
        rows = conn.execute("SELECT id, company, email, company_domain, manual_action_url FROM leads ORDER BY id").fetchall()
        assert len(rows) == 4
        assert rows[0]["email"] == "talent@linqia.com"
        assert rows[0]["company_domain"] == "linqia.com"
        assert rows[1]["email"] == "hr@romashka.ru"

        # 3. MCP ingest_discovered_leads also deduplicates vacancy_assisted by real company
        #    without overwriting original manual_action_url / manual_draft_text or downgrading direct 'vacancy'
        mcp_res = call_mcp_tool_handler(
            conn,
            "ingest_discovered_leads",
            {
                "leads": [
                    {
                        "name": "Linqia Growth",
                        "company": "LINQIA",
                        "segment": "vacancy_assisted",
                        "language": "en",
                        "source": "linkedin_jobs",
                        "manual_action_url": "https://www.linkedin.com/jobs/view/7009",
                        "manual_draft_text": "MCP dup",
                    }
                ]
            },
        )
        assert mcp_res["created_leads"] == 0
        assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 4
        linqia_row = conn.execute(
            "SELECT segment, manual_action_url, manual_draft_text FROM leads WHERE company = 'Linqia'"
        ).fetchone()
        assert linqia_row["segment"] == "vacancy_assisted"
        assert linqia_row["manual_action_url"] == "https://www.linkedin.com/jobs/view/7001"
        assert linqia_row["manual_draft_text"] == "Hey Linqia team"

        # Existing direct 'vacancy' lead MUST NOT be downgraded to 'vacancy_assisted' by MCP duplicate
        conn.execute(
            """
            INSERT INTO leads (name, company, username, segment, status, lead_source, created_at, updated_at)
            VALUES ('Direct HR', 'DirectBrand', 'direct_hr_tg', 'vacancy', 'new', 'hh_ru', '2026-12-04T00:00:00', '2026-12-04T00:00:00')
            """
        )
        conn.commit()
        mcp_vac_res = call_mcp_tool_handler(
            conn,
            "ingest_discovered_leads",
            {
                "leads": [
                    {
                        "name": "DirectBrand Jobs",
                        "company": "directbrand",
                        "segment": "vacancy_assisted",
                        "language": "en",
                        "source": "linkedin_jobs",
                        "manual_action_url": "https://www.linkedin.com/jobs/view/8001",
                        "manual_draft_text": "Should not downgrade",
                    }
                ]
            },
        )
        assert mcp_vac_res["created_leads"] == 0
        direct_row = conn.execute("SELECT segment FROM leads WHERE company = 'DirectBrand'").fetchone()
        assert direct_row["segment"] == "vacancy"
