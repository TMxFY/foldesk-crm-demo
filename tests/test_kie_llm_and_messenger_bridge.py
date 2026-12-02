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

    # Supports user's KIE_AI_API env var as well as KIE_API_KEY
    monkeypatch.setenv("KIE_AI_API", "kie-test-secret-123")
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

    # chain() skips /models when Kie is active and starts with gemini-3-8-flash-openai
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

    # Billing / quota 403 must stop retries immediately
    assert (
        relay_route.note_failure(
            "claude-sonnet-5",
            403,
            '{"error":{"code":"insufficient_user_quota","message":"credit wallet quota insufficient"}}',
        )
        is False
    )
    assert relay_route.is_billing_or_quota_error(402, "") is True
    assert relay_route.is_billing_or_quota_error(403, "Forbidden by Cloudflare") is False


def test_probe_llm_health_and_tg_llm_qualify_with_kie_ai_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from leadgen import relay_route, tg_llm_qualify

    _clear_llm_env(monkeypatch)
    relay_route.reset(loaded=False)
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
    monkeypatch.setenv("KIE_AI_API", "kie-empty-wallet")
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
        if ep == "hlrlookup.people.phone.verify":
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

    def fake_qualify(cands: list[dict[str, Any]], *, batch_size: int = 12, quarantine_out: Any = None) -> list[dict[str, Any]]:
        seen_in_qualify.extend(cands)
        return [{**c, "qualified": True, "icp_score": 86} for c in cands]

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
        assert dry_ph["tg_matched"] == 1
        assert conn.execute("SELECT username FROM leads WHERE id = 1").fetchone()[0] == ""

        # Apply -> updates username & telegram_user_id
        app_ph = backfill_phones_to_tg(conn, apply=True, tg_checker_client=fake_checker_client)
        assert app_ph["tg_matched"] == 1
        row1 = conn.execute("SELECT username, telegram_user_id FROM leads WHERE id = 1").fetchone()
        assert row1[0] == "omar_scent"
        assert row1[1] == 9001

        # Email-only lead -> blitzapi finds phone ($0.001) -> TG checker resolves @elena_vibe
        def mock_treg_phone(ep: str, **kw: Any) -> tuple[int, dict[str, Any], float]:
            if ep == "blitzapi.people.phone.find":
                return 200, {"found": True, "phone": "+447700900123"}, 0.001
            if ep == "hlrlookup.people.phone.verify":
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
        assert res_em["spent_usd"] == 0.001
        row2 = conn.execute("SELECT phone, username FROM leads WHERE id = 2").fetchone()
        assert row2[0] == "+447700900123"
        assert row2[1] == "elena_vibe"
