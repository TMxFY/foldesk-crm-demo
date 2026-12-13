from __future__ import annotations

import asyncio
import copy
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

from app import leadgen_settings
from leadgen import meta_ad_leads, tg_llm_qualify, treg_social_leads


def test_market_profile_switch_and_rollback_preserves_global_config() -> None:
    base = leadgen_settings.DEFAULT_LEADGEN_CONFIG
    assert base["active_market_profile"] == "global"
    assert base["b2b"]["sources"]["follower_graph"] is False

    cfg = copy.deepcopy(base)
    cfg["whales"]["geos"] = ["US", "CA"]
    cfg["enrichment"]["low_balance_warn_usd"] = 1.5
    cfg["active_market_profile"] = "gcc_december"
    snapshot = copy.deepcopy(cfg)

    effective = leadgen_settings.resolve_effective_market_config(cfg)
    assert cfg == snapshot  # must not mutate caller config
    assert effective["active_market_profile"] == "gcc_december"
    assert effective["whales"]["geos"][0] == "SA"
    assert effective["whales"]["gcc_eg_jo_strict_size"] is True
    assert effective["whales"]["gcc_clinic_whitelist"] is True
    assert float(effective["enrichment"]["low_balance_warn_usd"]) >= 5.0
    assert effective["enrichment"]["enrichment_sub_budget_usd"] == cfg["follower_graph"]["enrichment_sub_budget_usd"]
    assert effective["enrichment"]["discovery_sub_budget_usd"] == cfg["follower_graph"]["discovery_sub_budget_usd"]
    assert effective["enrichment"]["cpl_stop_usd"] == cfg["follower_graph"]["cpl_stop_usd"]
    assert effective["enrichment"]["contactout_for_all_fit_leads"] is cfg["follower_graph"]["contactout_for_all_fit_leads"]

    # Rollback to global restores base user settings without loss
    cfg["active_market_profile"] = "global"
    restored = leadgen_settings.resolve_effective_market_config(cfg)
    assert restored["whales"]["geos"] == ["US", "CA"]
    assert restored["enrichment"]["low_balance_warn_usd"] == 1.5


def test_clinic_whitelist_admits_large_gcc_clinics_keeps_solo_salon_banned() -> None:
    assert "Large aesthetic, dental, dermatology, telehealth" in tg_llm_qualify.SYSTEM_PROMPT
    assert "solopreneurs" in tg_llm_qualify.SYSTEM_PROMPT.lower()
    assert "b2b sales agencies" in tg_llm_qualify.SYSTEM_PROMPT.lower()


def test_tg_llm_qualify_retires_timed_out_model_and_enforces_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert tg_llm_qualify.TIMEOUT <= 35
    assert tg_llm_qualify.DEADLINE_SEC <= 220

    retired: list[tuple[str, int, str]] = []

    def fake_note_failure(model: str, status: int, detail: str) -> None:
        retired.append((model, status, detail))

    def fake_call_llm(batch: list[dict], model: str):
        if model == "slow-model":
            raise requests.Timeout("read timed out")
        return [
            {
                "is_lead": True,
                "icp_score": 88,
                "category": "E-com / D2C",
                "role": "Founder",
                "project": "AdamHealthApp",
                "project_url": "https://adamhealth.sa",
                "what_they_do": "Telehealth & skincare brand",
                "monetization": "ecom",
                "short_form_fit": True,
            }
            for _ in batch
        ]

    with (
        patch.object(tg_llm_qualify, "chain", return_value=["slow-model", "fast-model"]),
        patch.object(tg_llm_qualify, "note_failure", side_effect=fake_note_failure),
        patch.object(tg_llm_qualify, "call_llm", side_effect=fake_call_llm),
    ):
        out = tg_llm_qualify.call_llm_retry([{"idx": 0, "handle": "x", "text": "hello"}])

    assert len(out) == 1
    assert out[0]["is_lead"] is True
    assert out[0]["icp_score"] == 88
    assert retired.count(("slow-model", 408, "timeout")) == 2

    # Deadline enforcement in qualify_loaded keeps completed results & stops before exhausting wall clock
    monkeypatch.setenv("RELAYFAST_API_KEY", "test-key")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(tmp_path))
    calls = 0

    def slow_retry(batch: list[dict]):
        nonlocal calls
        calls += 1
        if batch[0].get("username") != "user_0":
            time.sleep(0.25)
        return [
            {
                "is_lead": True,
                "icp_score": 88,
                "category": "E-com / D2C",
                "role": "Founder",
                "project": r["project"],
                "project_url": r["project_url"],
                "what_they_do": "Skincare D2C brand",
                "monetization": "ecom",
                "short_form_fit": True,
            }
            for r in batch
        ]

    rows = [
        {
            "name": f"Founder {i}",
            "username": f"user_{i}",
            "bio": f"Founder of AdamHealthApp {i} selling skincare online",
            "project": f"AdamHealthApp {i}",
            "project_url": "https://adamhealth.sa",
            "segment": "b2b",
        }
        for i in range(6)
    ]
    with (
        patch.object(tg_llm_qualify, "DEADLINE_SEC", 0.05),
        patch.object(tg_llm_qualify, "call_llm_retry", side_effect=slow_retry),
        patch.object(tg_llm_qualify, "_run_typesafe_safely", return_value=[None] * len(rows)),
    ):
        qualified_rows, dropped = tg_llm_qualify.qualify_loaded(rows, batch_size=2)

    assert calls >= 1
    assert len(qualified_rows) >= 2
    assert dropped >= 2


def test_meta_and_treg_social_gcc_december_vs_global() -> None:
    q_global = meta_ad_leads.queries_for_day(date(2026, 12, 1), count=6, market_profile="global")
    q_gcc = meta_ad_leads.queries_for_day(date(2026, 12, 1), count=6, market_profile="gcc_december")
    assert q_global != q_gcc
    assert any(q in meta_ad_leads.ARABIC_GCC_SEARCH_QUERIES for q in q_gcc)

    c_global = meta_ad_leads.countries_for_day(date(2026, 12, 1), count=4, market_profile="global")
    c_gcc = meta_ad_leads.countries_for_day(date(2026, 12, 1), count=4, market_profile="gcc_december")
    assert "SA" in c_gcc
    assert c_global == meta_ad_leads.countries_for_day(date(2026, 12, 1), count=4)

    soc_global = treg_social_leads.buyer_queries(date(2026, 12, 1), market_profile="global")
    soc_gcc = treg_social_leads.buyer_queries(date(2026, 12, 1), market_profile="gcc_december")
    assert len(soc_gcc) >= len(soc_global)
    assert any("الرياض" in q or "السعودية" in q for q in soc_gcc)
