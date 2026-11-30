from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from leadgen import rootdata_leads  # noqa: E402
from leadgen.tg_to_gsheet import admit_discovered_row  # noqa: E402


def _days_ago_iso(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()


def _days_ago_ts(days: int) -> int:
    return int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())


@pytest.mark.parametrize(
    ("raw", "assume_millions", "expected"),
    [
        (2_500_000, False, 2_500_000.0),
        (5.5, True, 5_500_000.0),
        (0.4, True, 400_000.0),
        (1_200_000, True, 1_200_000.0),
        ("$3.2M", False, 3_200_000.0),
        ("$750K", False, 750_000.0),
        ("$1.5B", False, 1_500_000_000.0),
        ("$110,807,679", False, 110_807_679.0),
        ("12.5", True, 12_500_000.0),
        (None, False, None),
        (0, False, None),
        (-500000, False, None),
        ("Undisclosed", False, None),
        ("N/A", True, None),
        (True, False, None),
    ],
)
def test_parse_amount_usd_handles_raw_strings_millions_and_unpriced(
    raw: Any, assume_millions: bool, expected: float | None
) -> None:
    got = rootdata_leads.parse_amount_usd(raw, assume_millions_if_small=assume_millions)
    assert got == expected


def test_parse_announced_date_handles_iso_unix_yyyy_mm_and_rejects_future() -> None:
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

    assert rootdata_leads.parse_announced_date("2026-11-10", now_utc=now) == ("2026-11-10", 10)
    assert rootdata_leads.parse_announced_date("2026-11-15T08:30:00Z", now_utc=now) == ("2026-11-15", 5)

    ts_sec = int(datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc).timestamp())
    assert rootdata_leads.parse_announced_date(ts_sec, now_utc=now) == ("2026-11-05", 15)
    assert rootdata_leads.parse_announced_date(ts_sec * 1000, now_utc=now) == ("2026-11-05", 15)

    # RootData month-precision YYYY-MM
    assert rootdata_leads.parse_announced_date("2026-11", now_utc=now) == ("2026-11-20", 0)
    assert rootdata_leads.parse_announced_date("2026-10", now_utc=now) == ("2026-10-31", 20)
    iso_old, age_old = rootdata_leads.parse_announced_date("2026-08", now_utc=now) or ("", -1)
    assert iso_old == "2026-08-31"
    assert age_old > 30

    # Far future rejected
    assert rootdata_leads.parse_announced_date("2027-06-01", now_utc=now) is None
    assert rootdata_leads.parse_announced_date("", now_utc=now) is None


@pytest.mark.parametrize(
    ("record", "expected_ok", "expected_reason"),
    [
        (
            {
                "source_feed": "rootdata",
                "company": "TonPay Consumer Wallet",
                "description": "Consumer TON Telegram mini app wallet and card",
                "round_name": "Seed",
                "amount_usd": 4_000_000,
                "announced_date": "2026-11-15",
                "categories": ["TON", "Consumer Web3"],
                "chains": ["TON"],
            },
            True,
            "",
        ),
        (
            {
                "source_feed": "defillama_raises",
                "company": "BuilderKit",
                "description": "Open protocol tooling",
                "round_name": "Ecosystem Grant",
                "amount_usd": 2_000_000,
                "announced_date": "2026-11-15",
            },
            False,
            "grant_round",
        ),
        (
            {
                "source_feed": "rootdata",
                "company": "MysterySwap",
                "description": "Perpetual DEX on Arbitrum",
                "round_name": "Strategic",
                "amount_usd": None,
                "announced_date": "2026-11-15",
            },
            False,
            "unpriced",
        ),
        (
            {
                "source_feed": "defillama_raises",
                "company": "TinyPool",
                "description": "Small DeFi pool",
                "round_name": "Pre-Seed",
                "amount_usd": 250_000,
                "announced_date": "2026-11-15",
            },
            False,
            "below_min_raise",
        ),
        (
            {
                "source_feed": "defillama_raises",
                "company": "OldPerps",
                "description": "Perp trading terminal",
                "round_name": "Series A",
                "amount_usd": 12_000_000,
                "announced_date": "2026-09-01",
            },
            False,
            "stale_date",
        ),
        (
            {
                "source_feed": "rootdata",
                "company": "Apex Web3 Marketing Agency",
                "description": "Full-service web3 marketing agency and KOL advisory",
                "round_name": "Seed",
                "amount_usd": 3_000_000,
                "announced_date": "2026-11-16",
            },
            False,
            "agency_or_service",
        ),
        (
            {
                "source_feed": "rootdata",
                "company": "CertShield Security",
                "description": "Smart contract audit firm for L2 protocols",
                "round_name": "Seed",
                "amount_usd": 5_000_000,
                "announced_date": "2026-11-16",
                "categories": ["Security Audit"],
            },
            False,
            "agency_or_service",
        ),
        (
            {
                "source_feed": "rootdata",
                "company": "Stealth",
                "description": "AI agent startup",
                "round_name": "Seed",
                "amount_usd": 2_000_000,
                "announced_date": "2026-11-18",
            },
            False,
            "invalid_name",
        ),
    ],
)
def test_evaluate_funded_project_filters_grants_unpriced_stale_and_agencies(
    record: dict[str, Any], expected_ok: bool, expected_reason: str
) -> None:
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    ok, reason, score = rootdata_leads.evaluate_funded_project(
        record,
        max_age_days=30,
        min_raise_usd=500_000.0,
        now_utc=now,
    )
    assert ok is expected_ok
    assert reason == expected_reason
    if expected_ok:
        assert score > 0
    else:
        assert score == 0


def test_collect_rootdata_leads_full_pipeline_all_three_sources_and_cross_source_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROOTDATA_API_KEY", "test-rd-key-123")
    post_calls: list[dict[str, Any]] = []
    get_calls: list[str] = []

    def fake_post(url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
        post_calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return {
            "result": 200,
            "data": {
                "total": 4,
                "items": [
                    {
                        "id": 1001,
                        "project_id": 501,
                        "name": "TonPulse AI",
                        "one_liner": "Consumer AI trading copilot native to TON and Telegram",
                        "rounds": "Seed",
                        "amount": 6_500_000,
                        "valuation": 45_000_000,
                        "published_time": _days_ago_iso(4),
                        "website": "https://tonpulse.ai/",
                        "X": "https://twitter.com/tonpulse_ai",
                        "telegram": "https://t.me/tonpulse_official",
                        "source_url": "https://www.theblock.co/post/tonpulse",
                        "invests": [{"name": "Pantera Capital"}, {"name": "TON Ventures"}],
                        "tags": ["TON", "AI", "Trading"],
                    },
                    {
                        "id": 1002,
                        "project_id": 502,
                        "name": "HyperArena",
                        "one_liner": "Web3 gaming esports tournament platform",
                        "rounds": "Pre-Seed",
                        "amount": 1_800_000,
                        "published_time": _days_ago_iso(9),
                        "website": "https://hyperarena.gg",
                        "X": "https://x.com/hyperarena_gg",
                        "invests": [{"name": "Animoca Brands"}],
                        "tags": ["Gaming"],
                    },
                    {
                        "id": 1003,
                        "project_id": 503,
                        "name": "GrantReceiver",
                        "one_liner": "Open protocol tooling",
                        "rounds": "Foundation Grant",
                        "amount": 1_000_000,
                        "published_time": _days_ago_iso(2),
                    },
                    {
                        "id": 1004,
                        "project_id": 504,
                        "name": "AncientChain",
                        "one_liner": "Old DeFi protocol",
                        "rounds": "Series A",
                        "amount": 10_000_000,
                        "published_time": _days_ago_iso(65),
                    },
                ],
            },
        }

    def fake_get(url: str, *, headers: dict[str, str], timeout: float) -> tuple[int, Any]:
        get_calls.append(url)
        if url == rootdata_leads.DEFILLAMA_RAISES_URL:
            return 200, {
                "raises": [
                    # Duplicate of TonPulse AI (should merge investors/chains, NOT duplicate!)
                    {
                        "date": _days_ago_ts(4),
                        "name": "TonPulse AI",
                        "round": "Seed",
                        "amount": 6.5,
                        "chains": ["TON", "Base"],
                        "sector": "Consumer AI trading app",
                        "category": "DeFi",
                        "leadInvestors": ["Pantera Capital"],
                        "otherInvestors": ["Dragonfly"],
                        "source": "https://x.com/tonpulse_ai/status/999",
                    },
                    # Distinct fresh DefiLlama raise (in millions!)
                    {
                        "date": _days_ago_ts(6),
                        "name": "Velox Perps",
                        "round": "Series A",
                        "amount": 14.0,
                        "chains": ["Arbitrum", "Solana"],
                        "sector": "Perpetual DEX and copy trading terminal",
                        "category": "Derivatives",
                        "leadInvestors": ["Paradigm"],
                        "otherInvestors": ["Wintermute Ventures"],
                        "website": "https://veloxperps.xyz",
                        "source": "https://x.com/veloxperps/status/123456",
                    },
                    # Unpriced raise (must be skipped)
                    {
                        "date": _days_ago_ts(3),
                        "name": "StealthSwap",
                        "round": "Strategic",
                        "amount": None,
                        "sector": "DeFi exchange",
                    },
                    # Agency (must be skipped)
                    {
                        "date": _days_ago_ts(3),
                        "name": "Orbit Crypto PR Agency",
                        "round": "Seed",
                        "amount": 2.0,
                        "sector": "Web3 marketing agency",
                    },
                    # Stale raise (> 30 days)
                    {
                        "date": _days_ago_ts(45),
                        "name": "LegacyLend",
                        "round": "Series B",
                        "amount": 20.0,
                        "sector": "DeFi lending",
                    },
                ]
            }
        if url == rootdata_leads.COINGECKO_TRENDING_URL:
            return 200, {
                "coins": [
                    {
                        "item": {
                            "id": "bitcoin",
                            "name": "Bitcoin",
                            "symbol": "BTC",
                            "market_cap_rank": 1,
                            "data": {"market_cap": "$1,900,000,000,000"},
                        }
                    },
                    {
                        "item": {
                            "id": "evaa-protocol",
                            "name": "EVAA Protocol",
                            "symbol": "EVAA",
                            "slug": "evaa-protocol",
                            "market_cap_rank": 224,
                            "data": {
                                "market_cap": "$110,807,679",
                                "total_volume": "$495,771,261",
                                "content": {
                                    "description": "Decentralized lending platform native to TON and Telegram."
                                },
                            },
                        }
                    },
                ]
            }
        if "/api/v3/coins/evaa-protocol" in url:
            return 200, {
                "links": {
                    "homepage": ["https://app.evaa.finance/"],
                    "twitter_screen_name": "evaaprotocol",
                    "telegram_channel_identifier": "evaaprotocol",
                },
                "categories": ["Decentralized Finance (DeFi)", "TON Ecosystem"],
            }
        return 404, {}

    out_path = tmp_path / "rootdata_leads.jsonl"
    seen_path = tmp_path / "rootdata_seen.json"
    summary = rootdata_leads.collect_rootdata_leads(
        out_path,
        seen_path,
        limit=10,
        max_age_days=30,
        min_raise_usd=500_000.0,
        http_get_fn=fake_get,
        http_post_fn=fake_post,
    )

    assert len(post_calls) == 1
    assert post_calls[0]["url"] == rootdata_leads.ROOTDATA_FAC_URL
    assert post_calls[0]["headers"]["apikey"] == "test-rd-key-123"
    assert post_calls[0]["json"]["min_amount"] == 500000

    assert summary["collected"] == 4
    assert summary["sources_used"] == ["rootdata", "defillama_raises", "coingecko_trending"]
    assert summary["skipped_seen"] == 0
    assert summary["skipped_old"] == 2
    assert summary["output_path"] == str(out_path)

    rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 4
    companies = [r["company"] for r in rows]
    # Primary TON/AI VC raise must rank first ahead of CoinGecko trending proxy
    assert companies[0] == "TonPulse AI"
    assert set(companies) == {"TonPulse AI", "Velox Perps", "HyperArena", "EVAA Protocol"}
    assert companies.index("TonPulse AI") < companies.index("EVAA Protocol")
    assert companies.index("Velox Perps") < companies.index("EVAA Protocol")

    by_company = {r["company"]: r for r in rows}

    # Check merged TonPulse AI canonical schema
    tp = by_company["TonPulse AI"]
    assert tp["lead_source"] == "rootdata_funded"
    assert tp["segment"] == "whale"
    assert tp["website"] == "https://tonpulse.ai"
    assert tp["twitter_url"] == "https://x.com/tonpulse_ai"
    assert tp["founder_x"] == "https://x.com/tonpulse_ai"
    assert tp["username"] == ""
    assert tp["telegram_channel"] == "https://t.me/tonpulse_official"
    assert tp["extra"]["amount_usd"] == 6_500_000.0
    assert tp["extra"]["round_name"] == "Seed"
    assert set(tp["extra"]["investors"]) == {"Pantera Capital", "TON Ventures", "Dragonfly"}
    assert tp["extra"]["announced_date"] == _days_ago_iso(4)
    assert "TON" in tp["extra"]["chains"]

    # Check DefiLlama raise with millions normalization and X extracted from announcement tweet
    vx = by_company["Velox Perps"]
    assert vx["extra"]["amount_usd"] == 14_000_000.0
    assert vx["twitter_url"] == "https://x.com/veloxperps"
    assert vx["website"] == "https://veloxperps.xyz"
    assert vx["extra"]["investors"] == ["Paradigm", "Wintermute Ventures"]

    # Check CoinGecko enriched TON DeFi project
    ev = by_company["EVAA Protocol"]
    assert ev["lead_source"] == "rootdata_funded"
    assert ev["segment"] == "whale"
    assert ev["website"] == "https://app.evaa.finance"
    assert ev["twitter_url"] == "https://x.com/evaaprotocol"
    assert ev["telegram_channel"] == "https://t.me/evaaprotocol"
    assert ev["username"] == ""
    assert ev["extra"]["round_name"] == "CoinGecko Trending"
    assert ev["extra"]["amount_usd"] == 110_807_679.0
    assert "Trending on CoinGecko" in ev["bio"]
    assert not ev["bio"].startswith("Raised ")


def test_missing_rootdata_key_and_defillama_402_degrades_gracefully_to_coingecko(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROOTDATA_API_KEY", raising=False)

    def forbidden_post(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("RootData POST must not be called when ROOTDATA_API_KEY is absent")

    def fake_get(url: str) -> tuple[int, Any]:
        if url == rootdata_leads.DEFILLAMA_RAISES_URL:
            return 402, {"error": "Upgrade to the paid API plan"}
        if url == rootdata_leads.COINGECKO_TRENDING_URL:
            return 200, {
                "coins": [
                    {
                        "item": {
                            "id": "pepe",
                            "name": "Pepe Meme Coin",
                            "symbol": "PEPE",
                            "data": {"market_cap": "$4,000,000,000"},
                        }
                    },
                    {
                        "item": {
                            "id": "solana",
                            "name": "Solana",
                            "symbol": "SOL",
                            "data": {"market_cap": "$90,000,000,000"},
                        }
                    },
                    {
                        "item": {
                            "id": "aether-ai",
                            "name": "Aether AI",
                            "symbol": "AETH",
                            "slug": "aether-ai",
                            "website": "https://aetherai.app",
                            "twitter_screen_name": "aether_ai",
                            "data": {
                                "market_cap": "$18,500,000",
                                "total_volume": "$3,200,000",
                                "content": {
                                    "description": "Consumer AI agent app for mobile crypto trading"
                                },
                            },
                        }
                    },
                    {
                        "item": {
                            "id": "micro-unpriced",
                            "name": "ZeroCap Project",
                            "symbol": "ZCP",
                            "data": {"market_cap": "$0", "total_volume": "$0"},
                        }
                    },
                ]
            }
        return 404, {}

    out_path = tmp_path / "fallback.jsonl"
    seen_path = tmp_path / "fallback_seen.json"
    summary = rootdata_leads.collect_rootdata_leads(
        out_path,
        seen_path,
        limit=10,
        http_get_fn=fake_get,
        http_post_fn=forbidden_post,
    )

    assert summary["collected"] == 1
    assert summary["sources_used"] == ["coingecko_trending"]
    assert summary["skipped_seen"] == 0
    rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["company"] == "Aether AI"
    assert rows[0]["website"] == "https://aetherai.app"
    assert rows[0]["twitter_url"] == "https://x.com/aether_ai"
    assert rows[0]["lead_source"] == "rootdata_funded"
    assert rows[0]["segment"] == "whale"


def test_seen_dedup_across_runs_and_legacy_seen_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROOTDATA_API_KEY", raising=False)
    raises_payload = {
        "raises": [
            {
                "date": _days_ago_ts(2),
                "name": "NovaDEX",
                "round": "Seed",
                "amount": 5.0,
                "sector": "DeFi trading DEX",
                "website": "https://novadex.io",
                "twitter": "https://x.com/novadex_io",
                "leadInvestors": ["Polychain"],
            },
            {
                "date": _days_ago_ts(3),
                "name": "KiteAI",
                "round": "Pre-Seed",
                "amount": 2.0,
                "sector": "Consumer AI voice assistant",
                "website": "https://kiteai.xyz",
                "twitter": "https://x.com/kiteai_xyz",
                "leadInvestors": ["a16z CSX"],
            },
        ]
    }

    def fake_get_run1(url: str) -> tuple[int, Any]:
        if url == rootdata_leads.DEFILLAMA_RAISES_URL:
            return 200, raises_payload
        return 404, {}

    out1 = tmp_path / "run1.jsonl"
    seen_path = tmp_path / "seen.json"
    res1 = rootdata_leads.collect_rootdata_leads(
        out1, seen_path, limit=10, http_get_fn=fake_get_run1
    )
    assert res1["collected"] == 2
    assert res1["skipped_seen"] == 0
    assert seen_path.is_file()

    # Run 2 adds one new project alongside the 2 already-seen projects.
    raises_payload_run2 = {
        "raises": raises_payload["raises"]
        + [
            {
                "date": _days_ago_ts(1),
                "name": "TonSwap Pro",
                "round": "Seed",
                "amount": 3.5,
                "chains": ["TON"],
                "sector": "TON consumer wallet & swap",
                "website": "https://tonswap.pro",
                "twitter": "https://x.com/tonswap_pro",
                "leadInvestors": ["TON Ventures"],
            }
        ]
    }

    def fake_get_run2(url: str) -> tuple[int, Any]:
        if url == rootdata_leads.DEFILLAMA_RAISES_URL:
            return 200, raises_payload_run2
        return 404, {}

    out2 = tmp_path / "run2.jsonl"
    res2 = rootdata_leads.collect_rootdata_leads(
        out2, seen_path, limit=10, http_get_fn=fake_get_run2
    )
    assert res2["collected"] == 1
    assert res2["skipped_seen"] == 2
    rows2 = [json.loads(line) for line in out2.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [r["company"] for r in rows2] == ["TonSwap Pro"]


def test_sacred_rules_zero_bots_channels_in_username_and_static_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROOTDATA_API_KEY", "test-key")

    def fake_post(url: str, **kwargs: Any) -> dict[str, Any]:
        return {
            "result": 200,
            "data": {
                "items": [
                    {
                        "name": "PulseBotX",
                        "one_liner": "Consumer TON trading terminal",
                        "rounds": "Seed",
                        "amount": 3_000_000,
                        "published_time": _days_ago_iso(2),
                        "website": "https://pulsebotx.io",
                        "X": "https://x.com/pulsebotx",
                        "telegram": "https://t.me/pulsebotx_bot",
                        "founder_telegram": "@pulsebotx_bot",
                    },
                    {
                        "name": "OrbitalFi",
                        "one_liner": "AI DeFi yield app",
                        "rounds": "Seed",
                        "amount": 4_000_000,
                        "published_time": _days_ago_iso(2),
                        "website": "https://orbitalfi.app",
                        "X": "https://x.com/orbitalfi",
                        "telegram": "https://t.me/orbitalfi_official",
                        "founder_telegram": "https://t.me/orbitalfi_community",
                    },
                    {
                        "name": "ZephyrPay",
                        "one_liner": "TON consumer payments card",
                        "rounds": "Seed",
                        "amount": 5_000_000,
                        "published_time": _days_ago_iso(1),
                        "website": "https://zephyrpay.app",
                        "X": "https://x.com/zephyrpay",
                        "telegram": "https://t.me/zephyrpay_news",
                        "founder_telegram": "@alex_zephyr_founder",
                    },
                ]
            },
        }

    out_path = tmp_path / "sacred.jsonl"
    seen_path = tmp_path / "sacred_seen.json"
    summary = rootdata_leads.collect_rootdata_leads(
        out_path,
        seen_path,
        limit=10,
        http_get_fn=lambda url: (404, {}),
        http_post_fn=fake_post,
    )
    assert summary["collected"] == 3
    rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_name = {r["company"]: r for r in rows}

    # Bot handle must NEVER appear in username or links
    assert by_name["PulseBotX"]["username"] == ""
    assert by_name["PulseBotX"]["telegram_username"] == ""
    assert by_name["PulseBotX"]["tg_username"] == ""
    assert by_name["PulseBotX"]["telegram_channel"] == ""
    assert all("pulsebotx_bot" not in lk.lower() for lk in by_name["PulseBotX"]["links"])

    # Official/community channel handles must NEVER enter username, only telegram_channel
    assert by_name["OrbitalFi"]["username"] == ""
    assert by_name["OrbitalFi"]["telegram_username"] == ""
    assert by_name["OrbitalFi"]["telegram_channel"] == "https://t.me/orbitalfi_official"

    # Verified personal founder handle is preserved cleanly, while channel stays separate
    assert by_name["ZephyrPay"]["username"] == "alex_zephyr_founder"
    assert by_name["ZephyrPay"]["telegram_channel"] == "https://t.me/zephyrpay_news"

    # Downstream tg_to_gsheet admission compatibility
    admitted_x_only = admit_discovered_row(by_name["OrbitalFi"])
    assert admitted_x_only is not None
    assert admitted_x_only["username"] == ""
    assert admitted_x_only["founder_x"] == "https://x.com/orbitalfi"

    # Static Sacred Rule scan on production module source
    prod_src = (ROOT / "leadgen" / "rootdata_leads.py").read_text(encoding="utf-8")
    assert not re.search(r"creator\s*os", prod_src, re.I)
    assert "PYTEST_CURRENT_TEST" not in prod_src
    assert not re.search(r"\b[A-Z][A-Z0-9_]*_IN_TEST\b", prod_src)
    assert not re.search(r"^\s*with\s+sqlite3\.connect\(", prod_src, re.M)


def test_coingecko_skipped_when_vc_feeds_fill_limit_and_429_circuit_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROOTDATA_API_KEY", raising=False)
    called_urls: list[str] = []

    def fake_get_full(url: str) -> tuple[int, Any]:
        called_urls.append(url)
        if url == rootdata_leads.DEFILLAMA_RAISES_URL:
            return 200, {
                "raises": [
                    {
                        "date": _days_ago_ts(1),
                        "name": "AlphaPerps",
                        "round": "Seed",
                        "amount": 5.0,
                        "sector": "DeFi trading",
                        "website": "https://alphaperps.io",
                    },
                    {
                        "date": _days_ago_ts(2),
                        "name": "BetaAI",
                        "round": "Seed",
                        "amount": 4.0,
                        "sector": "Consumer AI app",
                        "website": "https://betaai.app",
                    },
                ]
            }
        raise AssertionError(f"CoinGecko should not be called when limit already met: {url}")

    summary = rootdata_leads.collect_rootdata_leads(
        tmp_path / "full.jsonl",
        tmp_path / "full_seen.json",
        limit=2,
        http_get_fn=fake_get_full,
    )
    assert summary["collected"] == 2
    assert summary["sources_used"] == ["defillama_raises"]
    assert called_urls == [rootdata_leads.DEFILLAMA_RAISES_URL]

    # Test 429 circuit breaker on CoinGecko detail endpoint
    detail_calls: list[str] = []

    def fake_get_429(url: str) -> tuple[int, Any]:
        if url == rootdata_leads.DEFILLAMA_RAISES_URL:
            return 402, {}
        if url == rootdata_leads.COINGECKO_TRENDING_URL:
            return 200, {
                "coins": [
                    {
                        "item": {
                            "id": "coin-one",
                            "name": "CoinOne DeFi",
                            "symbol": "ONE",
                            "data": {"market_cap": "$5,000,000"},
                        }
                    },
                    {
                        "item": {
                            "id": "coin-two",
                            "name": "CoinTwo AI",
                            "symbol": "TWO",
                            "data": {"market_cap": "$6,000,000"},
                        }
                    },
                ]
            }
        detail_calls.append(url)
        return 429, {"status": {"error_code": 429}}

    summary_429 = rootdata_leads.collect_rootdata_leads(
        tmp_path / "cg429.jsonl",
        tmp_path / "cg429_seen.json",
        limit=5,
        http_get_fn=fake_get_429,
    )
    assert summary_429["collected"] == 2
    assert len(detail_calls) == 1  # Stopped after first 429!


def test_limit_zero_and_cli_help(tmp_path: Path) -> None:
    out_path = tmp_path / "zero.jsonl"
    seen_path = tmp_path / "zero_seen.json"
    summary = rootdata_leads.collect_rootdata_leads(out_path, seen_path, limit=0)
    assert summary["collected"] == 0
    assert summary["sources_used"] == []
    assert out_path.read_text(encoding="utf-8") == ""

    proc = subprocess.run(
        [sys.executable, "-m", "leadgen.rootdata_leads", "--help"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--min-raise-usd" in proc.stdout
    assert "--max-age-days" in proc.stdout
