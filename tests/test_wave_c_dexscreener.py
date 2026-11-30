from __future__ import annotations

import ast
from datetime import date, timedelta
import json
from pathlib import Path
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from leadgen import dexscreener_leads, tg_group_admins  # noqa: E402


def _make_profile(
    *,
    chain_id: str = "ton",
    token_address: str = "EQTonPayProtocolAddress111111111111111111",
    description: str = "Non-custodial TON payments protocol and merchant checkout SDK.",
    links: list[dict[str, Any]] | None = None,
    total_amount: float = 250.0,
    amount: float | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    prof: dict[str, Any] = {
        "chainId": chain_id,
        "tokenAddress": token_address,
        "description": description,
        "totalAmount": total_amount,
        "url": url or f"https://dexscreener.com/{chain_id}/{token_address.lower()}",
    }
    if amount is not None:
        prof["amount"] = amount
    if links is not None:
        prof["links"] = links
    return prof


def _make_pair(
    *,
    chain_id: str = "ton",
    token_address: str = "EQTonPayProtocolAddress111111111111111111",
    name: str = "TonPay Protocol",
    symbol: str = "TPAY",
    pair_address: str = "EQPairAddr12345",
    dex_id: str = "stonfi",
    liquidity_usd: float = 185000.0,
    volume_h24: float = 92000.0,
    price_change_h24: float = 8.4,
    buys_h24: int = 410,
    sells_h24: int = 380,
    websites: list[dict[str, str]] | None = None,
    socials: list[dict[str, str]] | None = None,
    active_boosts: float = 250.0,
    fdv: float = 4_200_000.0,
    market_cap: float = 2_100_000.0,
) -> dict[str, Any]:
    return {
        "chainId": chain_id,
        "dexId": dex_id,
        "url": f"https://dexscreener.com/{chain_id}/{pair_address.lower()}",
        "pairAddress": pair_address,
        "baseToken": {
            "address": token_address,
            "name": name,
            "symbol": symbol,
        },
        "quoteToken": {
            "address": "EQQuoteToken",
            "name": "TON",
            "symbol": "TON",
        },
        "liquidity": {"usd": liquidity_usd, "base": 1_000_000, "quote": 50_000},
        "volume": {"h24": volume_h24, "h6": volume_h24 / 4.0},
        "priceChange": {"h24": price_change_h24},
        "txns": {"h24": {"buys": buys_h24, "sells": sells_h24}},
        "fdv": fdv,
        "marketCap": market_cap,
        "info": {
            "websites": websites if websites is not None else [{"url": "https://tonpay.app", "label": "Website"}],
            "socials": socials
            if socials is not None
            else [
                {"type": "twitter", "url": "https://x.com/tonpay_app"},
                {"type": "telegram", "url": "https://t.me/tonpay_community"},
            ],
        },
        "boosts": {"active": active_boosts},
    }


def test_extract_project_contacts_extracts_website_x_tg_and_isolates_bots_and_channels() -> None:
    profile = _make_profile(
        description=(
            "Cross-chain DeFi vaults featured by @celebrity_account. "
            "Launch bot https://t.me/tonpay_trade_bot and join https://t.me/tonpay_community. "
            "Contact team@tonpay.app"
        ),
        links=[
            {"url": "https://dexscreener.com/ton/fake"},
            {"url": "https://pump.fun/coin/xyz"},
            {"type": "telegram", "url": "https://t.me/tonpay_start_bot?startapp=home"},
            {"type": "telegram", "url": "https://t.me/tonpay_community"},
            {"type": "twitter", "url": "https://twitter.com/tonpay_app/status/123456"},
        ],
    )
    pair = _make_pair(
        websites=[
            {"url": "https://solscan.io/token/abc"},
            {"url": "https://tonpay.app"},
        ],
        socials=[
            {"type": "telegram", "url": "https://t.me/tonpay_helper_bot"},
            {"type": "twitter", "url": "https://x.com/tonpay_app"},
        ],
    )

    contacts = dexscreener_leads.extract_project_contacts(profile, pair)

    assert contacts["website"] == "https://tonpay.app"
    assert contacts["x_handle"] == "tonpay_app"
    assert contacts["twitter_url"] == "https://x.com/tonpay_app"
    assert contacts["tg_link"] == "https://t.me/tonpay_community"
    assert contacts["tg_channel"] == "tonpay_community"
    assert contacts["telegram_group"] == "https://t.me/tonpay_community"
    assert contacts["telegram_channel"] == "https://t.me/tonpay_community"
    assert contacts["email"] == "team@tonpay.app"

    # Sacred Rule: NEVER put *bot, public channels, or random @mentions in username!
    assert contacts["username"] == ""
    assert sorted(contacts["bot_handles"]) == [
        "tonpay_helper_bot",
        "tonpay_start_bot",
        "tonpay_trade_bot",
    ]
    assert all("bot" not in lnk.lower() for lnk in contacts["links"])


def test_extract_project_contacts_verified_founder_dm_vs_rejected_bot_and_channel() -> None:
    # Explicit personal founder DM is allowed only if genuinely personal
    profile_personal = _make_profile(
        description="Institutional DeFi protocol. Founder DM: @alex_tonbuilder",
        links=[
            {"url": "https://hypervault.fi"},
            {"type": "telegram", "url": "https://t.me/hypervault_official"},
        ],
    )
    c_personal = dexscreener_leads.extract_project_contacts(profile_personal, {})
    assert c_personal["username"] == "alex_tonbuilder"
    assert c_personal["tg_channel"] == "hypervault_official"
    assert c_personal["telegram_group"] == "https://t.me/hypervault_official"

    # Even if explicitly labeled "Founder DM", bots and official/channel/group handles are BLOCKED!
    for bad_handle in (
        "hypervault_bot",
        "HyperVaultBot",
        "hypervault_official",
        "hypervault_channel",
        "hypervault_news",
        "hypervault_support",
        "hypervault_group",
        "hypervault_chat",
    ):
        prof_bad = _make_profile(
            description=f"Protocol info. Founder DM: @{bad_handle}",
            links=[{"type": "telegram", "url": "https://t.me/hypervault_official"}],
        )
        c_bad = dexscreener_leads.extract_project_contacts(prof_bad, {})
        assert c_bad["username"] == "", f"Forbidden handle leaked into username: {bad_handle}"


def test_extract_project_contacts_invite_link_preserved_for_tg_group_admins() -> None:
    profile = _make_profile(
        links=[
            {"url": "https://zkbridge.fi"},
            {"type": "telegram", "url": "https://t.me/+AbCdEf987654"},
            {"type": "twitter", "url": "https://x.com/zkbridgefi"},
        ],
    )
    contacts = dexscreener_leads.extract_project_contacts(profile, {})
    assert contacts["tg_link"] == "https://t.me/+AbCdEf987654"
    assert contacts["telegram_group"] == "https://t.me/+AbCdEf987654"
    assert contacts["tg_channel"] == ""
    assert contacts["username"] == ""
    # Confirm Layer-0 tg_group_admins extracts the invite link cleanly
    assert tg_group_admins.extract_tg_group_handles_from_row(contacts) == [
        "https://t.me/+AbCdEf987654"
    ]


@pytest.mark.parametrize(
    ("profile_kw", "pair_kw", "expected_reject", "expected_reason"),
    [
        # Valid DeFi/TON whale project passes
        ({}, {}, False, ""),
        # Low liquidity rejected
        ({}, {"liquidity_usd": 12000.0, "volume_h24": 80000.0}, True, "low_liquidity"),
        # Low 24h volume rejected
        ({}, {"liquidity_usd": 90000.0, "volume_h24": 8500.0}, True, "low_volume_24h"),
        # Severe 24h rug collapse rejected
        ({}, {"price_change_h24": -94.2}, True, "rug_price_collapse"),
        # Zero-sell honeypot rejected
        ({}, {"buys_h24": 85, "sells_h24": 0}, True, "honeypot_zero_sells"),
        # Missing both website & socials rejected
        (
            {"links": [], "description": "DeFi protocol"},
            {"websites": [], "socials": []},
            True,
            "missing_website_and_socials",
        ),
        # Missing website rejected
        (
            {"links": [{"type": "twitter", "url": "https://x.com/noweb"}], "description": "DeFi protocol"},
            {"websites": [], "socials": [{"type": "twitter", "url": "https://x.com/noweb"}]},
            True,
            "missing_website",
        ),
        # Missing socials rejected
        (
            {"links": [{"url": "https://nosocials.fi"}], "description": "DeFi protocol"},
            {"websites": [{"url": "https://nosocials.fi"}], "socials": []},
            True,
            "missing_socials",
        ),
        # Hard meme / tap-to-mine spam rejected
        (
            {"description": "Dogetimus: the autobot of memes, rolling out to the moon 1000x memecoin"},
            {"name": "Dogetimus", "symbol": "DOGET"},
            True,
            "meme_spam",
        ),
        (
            {"description": "A Telegram mini-app where players tap-to-mine across 100 depth layers"},
            {"name": "AiDiglet", "symbol": "DIGS"},
            True,
            "meme_spam",
        ),
        # Soft meme spam without product/team rejected
        (
            {"description": "Cute Shiba Inu community vibes, ape in now"},
            {"name": "ShibaVibe", "symbol": "SHIBV"},
            True,
            "meme_spam_no_product",
        ),
        # Pump.fun Solana address without product/team rejected
        (
            {
                "chain_id": "solana",
                "token_address": "7Qc8aXhbXgRkoyVJb1scVhGFVJiGGtZBU69kEevMpump",
                "description": "Ani is back and ready to fly.",
            },
            {
                "chain_id": "solana",
                "token_address": "7Qc8aXhbXgRkoyVJb1scVhGFVJiGGtZBU69kEevMpump",
                "name": "Ani",
                "symbol": "ANI",
                "dex_id": "pumpswap",
            },
            True,
            "pumpfun_meme_no_product",
        ),
    ],
)
def test_is_rug_or_junk_token_filter_matrix(
    profile_kw: dict[str, Any],
    pair_kw: dict[str, Any],
    expected_reject: bool,
    expected_reason: str,
) -> None:
    prof = _make_profile(**profile_kw)
    pair = _make_pair(**pair_kw)
    contacts = dexscreener_leads.extract_project_contacts(prof, pair)
    rejected, reason = dexscreener_leads.is_rug_or_junk_token(
        prof,
        pair,
        contacts,
        min_liquidity_usd=25000.0,
        min_volume_24h_usd=15000.0,
    )
    assert rejected is expected_reject
    assert reason == expected_reason


def test_collect_dexscreener_leads_full_pipeline_schema_dedup_and_pair_selection(
    tmp_path: Path,
) -> None:
    out_path = tmp_path / "dex_leads.jsonl"
    seen_path = tmp_path / "dex_seen.json"

    ton_addr = "EQTonPayProtocolAddress111111111111111111"
    arb_addr = "0xAbCdEf1234567890AbCdEf1234567890AbCdEf12"
    rug_addr = "0x1111111111111111111111111111111111111111"
    meme_addr = "5YtkZNbeR3jtGhtFpFV6P2QiCUDjXdAqz3eDAepnpump"

    top_feed = [
        _make_profile(
            chain_id="arbitrum",
            token_address=arb_addr,
            total_amount=500.0,
            description="Perpetual DEX infrastructure & liquidity vaults on Arbitrum.",
            links=[
                {"url": "https://hypervault.fi"},
                {"type": "twitter", "url": "https://x.com/hypervaultfi"},
                {"type": "telegram", "url": "https://t.me/hypervault_chat"},
                {"type": "telegram", "url": "https://t.me/hypervault_alerts_bot"},
            ],
        ),
        _make_profile(
            chain_id="solana",
            token_address=meme_addr,
            total_amount=100.0,
            description="A Shiba Inu memecoin going to the moon.",
            links=[
                {"url": "https://pepeinu.site"},
                {"type": "twitter", "url": "https://x.com/pepeinu"},
            ],
        ),
    ]
    latest_feed = [
        # Duplicate of arb_addr with smaller amount -> must merge, keep max boost=500
        _make_profile(
            chain_id="arbitrum",
            token_address=arb_addr,
            total_amount=100.0,
            description="Short desc",
            links=[],
        ),
        _make_profile(
            chain_id="ton",
            token_address=ton_addr,
            total_amount=200.0,
            description="Non-custodial TON payments protocol and checkout SDK.",
            links=[
                {"url": "https://tonpay.app"},
                {"type": "telegram", "url": "https://t.me/tonpay_community"},
            ],
        ),
        _make_profile(
            chain_id="ethereum",
            token_address=rug_addr,
            total_amount=50.0,
            description="DeFi protocol with tiny liquidity.",
            links=[
                {"url": "https://tinyrug.fi"},
                {"type": "twitter", "url": "https://x.com/tinyrug"},
            ],
        ),
    ]

    # For arbitrum, return TWO pairs — must select the higher-liquidity one ($420k > $35k)!
    pairs_by_chain = {
        "arbitrum": [
            _make_pair(
                chain_id="arbitrum",
                token_address=arb_addr,
                name="HyperVault",
                symbol="HVP",
                pair_address="0xSmallPool",
                liquidity_usd=35000.0,
                volume_h24=20000.0,
                websites=[{"url": "https://hypervault.fi"}],
                socials=[
                    {"type": "twitter", "url": "https://x.com/hypervaultfi"},
                    {"type": "telegram", "url": "https://t.me/hypervault_chat"},
                ],
                active_boosts=500.0,
            ),
            _make_pair(
                chain_id="arbitrum",
                token_address=arb_addr,
                name="HyperVault",
                symbol="HVP",
                pair_address="0xMainPool",
                liquidity_usd=420000.0,
                volume_h24=195000.0,
                websites=[{"url": "https://hypervault.fi"}],
                socials=[
                    {"type": "twitter", "url": "https://x.com/hypervaultfi"},
                    {"type": "telegram", "url": "https://t.me/hypervault_chat"},
                ],
                active_boosts=500.0,
            ),
        ],
        "ton": [
            _make_pair(
                chain_id="ton",
                token_address=ton_addr,
                name="TonPay Protocol",
                symbol="TPAY",
                liquidity_usd=185000.0,
                volume_h24=92000.0,
                websites=[{"url": "https://tonpay.app"}],
                socials=[{"type": "telegram", "url": "https://t.me/tonpay_community"}],
                active_boosts=200.0,
            )
        ],
        "solana": [
            _make_pair(
                chain_id="solana",
                token_address=meme_addr,
                name="PepeInu",
                symbol="PINU",
                liquidity_usd=75000.0,
                volume_h24=80000.0,
                websites=[{"url": "https://pepeinu.site"}],
                socials=[{"type": "twitter", "url": "https://x.com/pepeinu"}],
            )
        ],
        "ethereum": [
            _make_pair(
                chain_id="ethereum",
                token_address=rug_addr,
                name="TinyRug DeFi",
                symbol="TRUG",
                liquidity_usd=4500.0,
                volume_h24=30000.0,
                websites=[{"url": "https://tinyrug.fi"}],
                socials=[{"type": "twitter", "url": "https://x.com/tinyrug"}],
            )
        ],
    }

    called_urls: list[str] = []

    def fake_http_get(url: str) -> tuple[int, Any]:
        called_urls.append(url)
        if url == dexscreener_leads.DEXSCREENER_BOOSTS_TOP_URL:
            return 200, top_feed
        if url == dexscreener_leads.DEXSCREENER_BOOSTS_LATEST_URL:
            return 200, latest_feed
        if "/tokens/v1/" in url:
            chain = url.split("/tokens/v1/", 1)[1].split("/", 1)[0]
            return 200, pairs_by_chain.get(chain, [])
        return 404, None

    res1 = dexscreener_leads.collect_dexscreener_leads(
        output_path=out_path,
        seen_path=seen_path,
        limit=40,
        min_liquidity_usd=25000.0,
        min_volume_24h_usd=15000.0,
        http_get_fn=fake_http_get,
    )

    assert res1 == {
        "collected": 2,
        "skipped_rug": 2,
        "skipped_seen": 0,
        "output_path": str(out_path),
    }

    rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2

    # Ordered by highest boost spend first: HyperVault (500) -> TonPay Protocol (200)
    first, second = rows[0], rows[1]
    assert first["company"] == "HyperVault"
    assert first["lead_source"] == "dexscreener_boosts"
    assert first["source"] == "dexscreener_boosts"
    assert first["segment"] == "whale"
    assert first["category"] == "Crypto / Web3"
    assert first["website"] == "https://hypervault.fi"
    assert first["twitter_url"] == "https://x.com/hypervaultfi"
    assert first["telegram_channel"] == "https://t.me/hypervault_chat"
    assert first["telegram_group"] == "https://t.me/hypervault_chat"
    assert first["username"] == ""
    assert first["telegram_username"] == ""
    assert first["tg_username"] == ""
    assert first["extra"]["boost_amount"] == 500.0
    assert first["extra"]["chain_id"] == "arbitrum"
    assert first["extra"]["liquidity_usd"] == 420000.0
    assert first["extra"]["volume_24h_usd"] == 195000.0
    assert first["extra"]["pair_address"] == "0xMainPool"
    assert first["extra"]["bot_handles"] == ["hypervault_alerts_bot"]
    assert all("bot" not in lnk.lower() for lnk in first["links"])

    # Verify Layer-0 tg_group_admins seamlessly extracts the group handle from emitted rows!
    assert tg_group_admins.extract_tg_group_handles_from_row(first) == ["hypervault_chat"]
    assert tg_group_admins.extract_tg_group_handles_from_row(second) == ["tonpay_community"]

    # Second run: previously collected tokens are skipped via seen_path BEFORE /tokens/v1/ lookup!
    called_urls.clear()
    res2 = dexscreener_leads.collect_dexscreener_leads(
        output_path=out_path,
        seen_path=seen_path,
        limit=40,
        http_get_fn=fake_http_get,
    )
    assert res2["collected"] == 0
    assert res2["skipped_seen"] == 2
    assert res2["skipped_rug"] == 2
    # Arbitrum & TON were already seen -> their /tokens/v1/ endpoints were NOT called!
    assert not any("/tokens/v1/arbitrum/" in u or "/tokens/v1/ton/" in u for u in called_urls)


def test_collect_dexscreener_leads_cross_token_domain_dedup_and_expired_seen_pruning(
    tmp_path: Path,
) -> None:
    out_path = tmp_path / "dex_leads.jsonl"
    seen_path = tmp_path / "dex_seen.json"

    old_day = (date.today() - timedelta(days=120)).isoformat()
    today_day = date.today().isoformat()
    seen_path.write_text(
        json.dumps(
            {
                "seen": {
                    "dex:ton:eqexpired": old_day,
                    "site:alreadyseen.fi": today_day,
                }
            }
        ),
        encoding="utf-8",
    )

    # One brand-new token whose website matches alreadyseen.fi (must be skipped_seen!),
    # plus one expired token that should now be re-admitted.
    feed = [
        _make_profile(
            chain_id="base",
            token_address="0xNewTokenSameSite",
            total_amount=300.0,
            description="DeFi lending protocol.",
            links=[
                {"url": "https://alreadyseen.fi"},
                {"type": "twitter", "url": "https://x.com/alreadyseenfi"},
            ],
        ),
        _make_profile(
            chain_id="ton",
            token_address="EQExpired",
            total_amount=150.0,
            description="TON cross-chain bridge protocol.",
            links=[
                {"url": "https://freshbridge.ton.org"},
                {"type": "telegram", "url": "https://t.me/freshbridge_group"},
            ],
        ),
    ]

    def fake_get(url: str) -> tuple[int, Any]:
        if url == dexscreener_leads.DEXSCREENER_BOOSTS_TOP_URL:
            return 200, feed
        if url == dexscreener_leads.DEXSCREENER_BOOSTS_LATEST_URL:
            return 200, []
        if "/tokens/v1/base/" in url:
            return 200, {
                "pairs": [
                    _make_pair(
                        chain_id="base",
                        token_address="0xNewTokenSameSite",
                        name="AlreadySeen Finance",
                        websites=[{"url": "https://alreadyseen.fi"}],
                        socials=[{"type": "twitter", "url": "https://x.com/alreadyseenfi"}],
                    )
                ]
            }
        if "/tokens/v1/ton/" in url:
            return 200, [
                _make_pair(
                    chain_id="ton",
                    token_address="EQExpired",
                    name="FreshBridge",
                    websites=[{"url": "https://freshbridge.ton.org"}],
                    socials=[{"type": "telegram", "url": "https://t.me/freshbridge_group"}],
                )
            ]
        return 404, None

    res = dexscreener_leads.collect_dexscreener_leads(
        output_path=out_path,
        seen_path=seen_path,
        limit=10,
        http_get_fn=fake_get,
    )
    assert res["collected"] == 1
    assert res["skipped_seen"] == 1
    assert res["skipped_rug"] == 0

    rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [r["company"] for r in rows] == ["FreshBridge"]


def test_collect_dexscreener_leads_batches_30_addresses_and_respects_limit_and_http_errors(
    tmp_path: Path,
) -> None:
    out_path = tmp_path / "dex_batch.jsonl"
    seen_path = tmp_path / "dex_batch_seen.json"

    # 35 tokens on base -> must chunk into 2 calls (30 + 5)
    profiles = [
        _make_profile(
            chain_id="base",
            token_address=f"0x{idx:040x}",
            total_amount=float(100 + idx),
            description=f"Base DeFi yield protocol #{idx}",
            links=[
                {"url": f"https://protocol{idx}.fi"},
                {"type": "twitter", "url": f"https://x.com/protocol{idx}"},
            ],
        )
        for idx in range(35)
    ]

    token_batch_sizes: list[int] = []

    def fake_get(url: str) -> tuple[int, Any]:
        if url == dexscreener_leads.DEXSCREENER_BOOSTS_TOP_URL:
            return 200, profiles
        if url == dexscreener_leads.DEXSCREENER_BOOSTS_LATEST_URL:
            raise ConnectionError("transient network failure")
        if "/tokens/v1/base/" in url:
            addrs = url.split("/tokens/v1/base/", 1)[1].split(",")
            token_batch_sizes.append(len(addrs))
            return 200, [
                _make_pair(
                    chain_id="base",
                    token_address=addr,
                    name=f"Protocol {addr[-4:]}",
                    websites=[{"url": f"https://proto-{addr[-4:]}.fi"}],
                    socials=[{"type": "twitter", "url": f"https://x.com/proto_{addr[-4:]}"}],
                )
                for addr in addrs
            ]
        return 500, None

    res = dexscreener_leads.collect_dexscreener_leads(
        output_path=out_path,
        seen_path=seen_path,
        limit=5,
        http_get_fn=fake_get,
    )
    assert token_batch_sizes == [30, 5]
    assert res["collected"] == 5

    # limit=0 writes empty file without making network calls
    calls_zero: list[str] = []
    res_zero = dexscreener_leads.collect_dexscreener_leads(
        output_path=tmp_path / "zero.jsonl",
        seen_path=tmp_path / "zero_seen.json",
        limit=0,
        http_get_fn=lambda u: calls_zero.append(u),
    )
    assert res_zero["collected"] == 0
    assert calls_zero == []


def test_cli_main_invokes_collector_and_prints_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, Any] = {}

    def fake_collect(
        output_path: Path,
        seen_path: Path,
        *,
        limit: int = 40,
        min_liquidity_usd: float = 25000.0,
        min_volume_24h_usd: float = 15000.0,
        http_get_fn: Any = None,
    ) -> dict[str, Any]:
        captured.update(
            {
                "output_path": Path(output_path),
                "seen_path": Path(seen_path),
                "limit": limit,
                "min_liquidity_usd": min_liquidity_usd,
                "min_volume_24h_usd": min_volume_24h_usd,
            }
        )
        return {
            "collected": 3,
            "skipped_rug": 1,
            "skipped_seen": 0,
            "output_path": str(output_path),
        }

    monkeypatch.setattr(dexscreener_leads, "collect_dexscreener_leads", fake_collect)
    rc = dexscreener_leads.main(
        [
            "--output",
            str(tmp_path / "out.jsonl"),
            "--seen",
            str(tmp_path / "seen.json"),
            "--limit",
            "15",
            "--min-liquidity",
            "50000",
            "--min-volume",
            "20000",
        ]
    )
    assert rc == 0
    assert captured["limit"] == 15
    assert captured["min_liquidity_usd"] == 50000.0
    assert captured["min_volume_24h_usd"] == 20000.0
    stdout_payload = json.loads(capsys.readouterr().out)
    assert stdout_payload["collected"] == 3


def test_sacred_rules_static_hygiene_on_dexscreener_module() -> None:
    src = (ROOT / "leadgen" / "dexscreener_leads.py").read_text(encoding="utf-8")
    forbidden_brand = "Creator" + "OS"
    assert forbidden_brand.lower() not in src.lower()
    assert "PYTEST_CURRENT_TEST" not in src
    assert 'sys.modules["pytest"]' not in src
    assert "sys.modules.get(\"pytest\")" not in src

    tree = ast.parse(src)
    bare_except_pass = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
            if node.type is None or (isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")):
                bare_except_pass += 1
    assert bare_except_pass == 0
