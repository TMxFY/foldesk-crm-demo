from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from leadgen import tg_catalog_discovery, tg_channel_graph  # noqa: E402


def test_max_ro_joins_per_day_tightened_to_5() -> None:
    assert tg_catalog_discovery.MAX_RO_JOINS_PER_DAY == 5


def test_extract_invite_links_from_text_dedup_and_case_preserved() -> None:
    sample = (
        "Private founders chat: https://t.me/+AbCdEf123456! "
        "Legacy link: http://www.telegram.me/joinchat/ZyXwVu987654, "
        "Duplicate plus link: t.me/+AbCdEf123456) "
        "Equivalent joinchat hash (dup code): https://t.me/joinchat/AbCdEf123456 "
        "Case-distinct hash: https://t.me/+abcdef123456 "
        "Bare dog link: telegram.dog/+DogInvite9988 "
        "Public handle (must skip): https://t.me/saasfounders "
        "Too short (must skip): https://t.me/+abc12"
    )
    links = tg_channel_graph.extract_invite_links_from_text(sample)
    assert links == [
        "https://t.me/+AbCdEf123456",
        "https://t.me/joinchat/ZyXwVu987654",
        "https://t.me/+abcdef123456",
        "https://t.me/+DogInvite9988",
    ]
    assert tg_channel_graph.extract_invite_links_from_text("") == []


def test_graph_seeds_removed_gamedev_ru_and_expanded_clean() -> None:
    seeds = tg_channel_graph.DEFAULT_GRAPH_SEED_CHANNELS
    lows = [s.lower() for s in seeds]
    assert "gamedev_ru" not in lows
    assert len(set(lows)) == len(seeds)
    for expected in ("revenuecat", "superwall", "tiktokshop_us", "hyrotrading", "fundednext_official"):
        assert expected in lows
    for handle in seeds:
        assert not tg_channel_graph.is_bot_handle(handle), f"Bot in seeds: {handle}"
        assert not tg_catalog_discovery._is_junk_channel(handle), f"Junk in seeds: {handle}"


def test_graph_crawl_harvests_invite_links_into_state_and_skips_spam(tmp_path: Path) -> None:
    state_file = tmp_path / "channel_graph_seen.json"
    out_file = tmp_path / "graph_leads.jsonl"
    linked_file = tmp_path / "discovered_comment_channels.txt"

    class FakeChannel:
        def __init__(self, cid: int, username: str, title: str, subs: int = 1200) -> None:
            self.id = cid
            self.username = username
            self.title = title
            self.participants_count = subs

    class FakeMsg:
        def __init__(self, text: str) -> None:
            self.message = text

    data = {
        "clean_app_ch": {
            "entity": FakeChannel(101, "clean_app_ch", "Consumer App Growth", 2100),
            "about": "DM @app_founder | VIP chat https://t.me/+CleanAppInv99",
            "messages": [
                FakeMsg("Join our private ASO room https://t.me/joinchat/AsoRoomInv88"),
            ],
        },
        "casino_spam_ch": {
            "entity": FakeChannel(102, "casino_spam_ch", "Best Crypto Casino 1win", 3000),
            "about": "Слоты и казино! Залетай https://t.me/+BadCasinoInv77",
            "messages": [FakeMsg("Фриспины https://t.me/+BadCasinoInv66")],
        },
        "mega_news_ch": {
            "entity": FakeChannel(103, "mega_news_ch", "Mega News", 250_000),
            "about": "News https://t.me/+TooBigInv5555",
            "messages": [],
        },
    }

    class FakeClient:
        async def get_entity(self, tgt: Any) -> Any:
            return data[str(tgt).lstrip("@").lower()]["entity"]

        async def get_messages(self, entity: Any, limit: int = 5) -> list[Any]:
            return data[entity.username]["messages"][:limit]

        async def __call__(self, req: Any) -> Any:
            name = req.__class__.__name__
            if name == "GetFullChannelRequest":
                info = data[req.channel.username]
                return SimpleNamespace(
                    full_chat=SimpleNamespace(
                        about=info["about"],
                        participants_count=info["entity"].participants_count,
                        linked_chat_id=None,
                    ),
                    chats=[info["entity"]],
                )
            if name == "GetFullUserRequest":
                return SimpleNamespace(
                    users=[SimpleNamespace(id=900, username="app_founder", first_name="Tim", last_name="", bot=False)],
                    full_user=SimpleNamespace(about="Founder"),
                )
            raise NotImplementedError(name)

    asyncio.run(
        tg_channel_graph.crawl_channel_graph(
            client=FakeClient(),
            seeds=["clean_app_ch", "casino_spam_ch", "mega_news_ch"],
            depth=0,
            limit=10,
            state_path=str(state_file),
            output_path=str(out_file),
            linked_chats_path=str(linked_file),
            delay=0.0,
        )
    )

    state_blob = json.loads(state_file.read_text(encoding="utf-8"))
    invites = state_blob.get("discovered_invite_links") or []
    assert "https://t.me/+CleanAppInv99" in invites
    assert "https://t.me/joinchat/AsoRoomInv88" in invites
    assert "https://t.me/+BadCasinoInv77" not in invites
    assert "https://t.me/+BadCasinoInv66" not in invites
    assert "https://t.me/+TooBigInv5555" not in invites


def test_score_tg_chat_candidate_matrix() -> None:
    # 1) High-signal founder / ASO / RevenueCat chat in sweet spot -> high score & AUTO_JOIN_RO
    top_chat = tg_catalog_discovery.score_tg_chat_candidate(
        {
            "handle": "appgrowth_founders",
            "title": "Mobile App Growth & ASO Founders Chat",
            "bio": "English community for RevenueCat, Superwall & TikTok UGC subscription app founders",
            "subscribers": 2400,
            "has_comments": True,
        }
    )
    assert top_chat["chat_quality_score"] >= 85
    assert top_chat["join_recommendation"] == "AUTO_JOIN_RO"

    # 2) E-com / TikTok Shop export founder chat -> AUTO_JOIN_RO
    ecom_chat = tg_catalog_discovery.score_tg_chat_candidate(
        {
            "handle": "tiktok_shop_founders_us",
            "title": "US TikTok Shop & Amazon FBA Founders Group",
            "bio": "D2C export brands scaling US traffic and Shopify UGC",
            "subscribers": 900,
            "kind": "supergroup",
        }
    )
    assert ecom_chat["chat_quality_score"] >= 70
    assert ecom_chat["join_recommendation"] == "AUTO_JOIN_RO"

    # 3) Compliant prop trading / perp dex CMO group -> AUTO_JOIN_RO
    prop_chat = tg_catalog_discovery.score_tg_chat_candidate(
        {
            "handle": "prop_firm_cmo_club",
            "title": "Prop Firm & Perp DEX Founders Growth Club",
            "bio": "CMO & growth leads building compliant crypto wallets and funded trader apps",
            "subscribers": 1500,
            "has_comments": True,
        }
    )
    assert prop_chat["chat_quality_score"] >= 75
    assert prop_chat["join_recommendation"] == "AUTO_JOIN_RO"

    # 4) Clean private invite link -> ALWAYS MANUAL_INVITE_REVIEW (never AUTO_JOIN_RO)
    invite = tg_catalog_discovery.score_tg_chat_candidate(
        {
            "url": "https://t.me/+RevenueCatVip99",
            "snippet": "Private RevenueCat & Superwall subscription app founders chat — DM or join here",
            "source_platform": "x",
        }
    )
    assert invite["is_invite"] is True
    assert invite["invite_code"] == "RevenueCatVip99"
    assert invite["chat_quality_score"] >= 40
    assert invite["join_recommendation"] == "MANUAL_INVITE_REVIEW"

    # 5) Hard red flags -> score 0 and SKIP (OFM, casino, memecoin, airdrop, job board, bots)
    red_flags = [
        {"handle": "ofm_agency_chat", "title": "OFM OnlyFans Chatter Network", "subscribers": 2000},
        {"handle": "vip_slots_hub", "title": "Crypto Casino & 1win Betting Club", "subscribers": 3000},
        {"handle": "solana_gems_chat", "title": "Next 100x Memecoin Pump & Dump Group", "subscribers": 4000},
        {"handle": "free_drops_hub", "title": "Daily Airdrop Giveaway & Free Signals", "subscribers": 1500},
        {"handle": "remote_work_feed", "title": "Job Board & Remote Vacancies Channel", "subscribers": 2500},
        {"handle": "helper_growth_bot", "title": "Founders Chat Bot", "subscribers": 500},
        {"url": "https://t.me/+CasinoInvite99", "snippet": "Private casino slots VIP invite"},
    ]
    for bad in red_flags:
        scored = tg_catalog_discovery.score_tg_chat_candidate(bad)
        assert scored["chat_quality_score"] == 0, f"Expected 0 for {bad}, got {scored}"
        assert scored["join_recommendation"] == "SKIP", f"Expected SKIP for {bad}, got {scored}"

    # 6) Dead (<50) and giant (>100k) public chats are penalized and SKIPped
    dead = tg_catalog_discovery.score_tg_chat_candidate(
        {
            "handle": "tiny_aso_chat",
            "title": "ASO Founders Chat",
            "bio": "RevenueCat subscription apps",
            "subscribers": 15,
            "has_comments": True,
        }
    )
    giant = tg_catalog_discovery.score_tg_chat_candidate(
        {
            "handle": "giant_aso_swamp",
            "title": "ASO Founders Chat",
            "bio": "RevenueCat subscription apps",
            "subscribers": 250_000,
            "has_comments": True,
        }
    )
    assert dead["chat_quality_score"] < top_chat["chat_quality_score"]
    assert giant["chat_quality_score"] < top_chat["chat_quality_score"]
    assert dead["join_recommendation"] == "SKIP"
    assert giant["join_recommendation"] == "SKIP"


def test_discover_high_signal_tg_chats_via_social_mocked_and_budget_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUDGET_PAID_ALLOWED", "1")
    invite_queue = tmp_path / "discovered_invite_chats.jsonl"
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_treg(endpoint: str, *, method: str = "POST", data: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append((endpoint, dict(data or {})))
        if endpoint == "anyapi.x.search.posts":
            return {
                "costUsd": 0.00075,
                "output": {
                    "data": {
                        "items": [
                            {
                                "id": "111",
                                "authorUsername": "indie_ceo",
                                "text": (
                                    "Sharing our RevenueCat & ASO founders Telegram chat "
                                    "https://t.me/+XAppInvite123 and public mirror https://t.me/aso_builders_chat "
                                    "(ignore @x_only_mention and bot https://t.me/aso_helper_bot)"
                                ),
                            },
                            {
                                "id": "222",
                                "authorUsername": "spam_bot_x",
                                "text": "Join memecoin airdrop casino https://t.me/+BadMemecoinInv1 and https://t.me/vip_casino_spam",
                            },
                        ]
                    }
                },
            }
        if endpoint == "anyapi.reddit.search":
            return {
                "costUsd": 0.0012,
                "output": {
                    "data": {
                        "posts": [
                            {
                                "title": "Best Telegram group for TikTok Shop & Shopify D2C founders?",
                                "selftext": "We hang out at https://t.me/joinchat/RedditEcomInv456 and https://t.me/dtc_export_group",
                                "permalink": "/r/ecommerce/comments/abc/tg_group/",
                                "url": "https://www.reddit.com/r/ecommerce/comments/abc/tg_group/",
                            }
                        ]
                    }
                },
            }
        if endpoint == "serper.web.search":
            return {
                "costUsd": 0.001,
                "organic": [
                    {
                        "title": "Prop Firm Founders TG",
                        "link": "https://example.com/prop-list",
                        "snippet": "Invite link https://t.me/+WebPropInvite789 for prop trading & perp dex CMOs",
                    }
                ],
            }
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    rows = tg_catalog_discovery.discover_high_signal_tg_chats_via_social(
        treg_fn=fake_treg,
        max_queries=8,
        budget_cap_usd=0.05,
        out_invite_queue=invite_queue,
    )
    assert len(calls) == 8
    endpoints_used = {ep for ep, _ in calls}
    assert {"anyapi.x.search.posts", "anyapi.reddit.search", "serper.web.search"} == endpoints_used

    # Invite links persisted cleanly without spam/memecoin/casino invites
    assert invite_queue.is_file()
    q_rows = [json.loads(line) for line in invite_queue.read_text(encoding="utf-8").splitlines() if line.strip()]
    q_codes = {r["invite_code"] for r in q_rows}
    assert q_codes == {"XAppInvite123", "RedditEcomInv456", "WebPropInvite789"}
    for qr in q_rows:
        assert set(qr.keys()) >= {
            "url",
            "invite_code",
            "source_platform",
            "source_url",
            "snippet",
            "cluster",
            "discovered_at",
            "chat_quality_score",
            "join_recommendation",
        }
        assert qr["join_recommendation"] == "MANUAL_INVITE_REVIEW"
        assert qr["url"].startswith("https://t.me/")

    # Public handles parsed, bots & X @mentions excluded
    handles = {r["handle"] for r in rows if not r["is_invite"]}
    assert "aso_builders_chat" in handles
    assert "dtc_export_group" in handles
    assert "aso_helper_bot" not in handles
    assert "x_only_mention" not in handles

    # Budget cap strictly enforced (0.002 allows 1 X call $0.00075 + 1 Reddit call $0.0012 = $0.00195, stops before 3rd!)
    calls.clear()
    tg_catalog_discovery.discover_high_signal_tg_chats_via_social(
        treg_fn=fake_treg,
        max_queries=8,
        budget_cap_usd=0.002,
        out_invite_queue=tmp_path / "budget_capped_invites.jsonl",
    )
    assert len(calls) == 2

    # Zero budget / BUDGET_PAID_ALLOWED=0 -> 0 calls
    calls.clear()
    assert (
        tg_catalog_discovery.discover_high_signal_tg_chats_via_social(
            treg_fn=fake_treg,
            max_queries=8,
            budget_cap_usd=0.0,
            out_invite_queue=tmp_path / "zero_invites.jsonl",
        )
        == []
    )
    monkeypatch.setenv("BUDGET_PAID_ALLOWED", "0")
    assert (
        tg_catalog_discovery.discover_high_signal_tg_chats_via_social(
            treg_fn=fake_treg,
            max_queries=8,
            budget_cap_usd=0.05,
            out_invite_queue=tmp_path / "blocked_invites.jsonl",
        )
        == []
    )
    assert calls == []


def test_export_ranked_tg_chats_report_writes_json_and_three_ru_tables(tmp_path: Path) -> None:
    out_json = tmp_path / "ranked_chats.json"
    out_md = tmp_path / "ranked_chats.md"

    candidates = [
        {
            "handle": "appgrowth_chat",
            "title": "Mobile App Growth & ASO Founders Chat",
            "bio": "RevenueCat & Superwall subscription app founders",
            "subscribers": 1800,
            "kind": "supergroup",
            "has_comments": True,
            "cluster": "consumer_apps_aso",
            "source_platform": "x",
        },
        {
            "handle": "revenuecat_notes",
            "title": "RevenueCat & Paywall Growth Channel",
            "bio": "Subscription app case studies with discussion",
            "subscribers": 3200,
            "kind": "channel",
            "linked_chat_id": 777123,
            "has_comments": True,
            "cluster": "consumer_apps_aso",
            "source_platform": "graph",
        },
        {
            "url": "https://t.me/+ClosedDtcClub42",
            "snippet": "Closed TikTok Shop & Shopify D2C founders group | US export",
            "source_platform": "reddit",
            "source_url": "https://www.reddit.com/r/ecommerce/comments/xyz/",
            "cluster": "ecom_us_export",
        },
        {
            "handle": "scam_casino_vip",
            "title": "Casino Slots & Airdrop Signals",
            "subscribers": 5000,
        },
    ]

    report = tg_catalog_discovery.export_ranked_tg_chats_report(candidates, out_json, out_md)
    assert report["max_ro_joins_per_day"] == 5
    assert report["counts"] == {
        "total_unique": 4,
        "open_ro_chats": 1,
        "comment_channels": 1,
        "private_invites": 1,
        "skipped": 1,
    }
    assert out_json.is_file()
    assert out_md.is_file()

    saved_json = json.loads(out_json.read_text(encoding="utf-8"))
    assert saved_json["open_ro_chats"][0]["handle"] == "appgrowth_chat"
    assert saved_json["comment_channels"][0]["handle"] == "revenuecat_notes"
    assert saved_json["private_invites"][0]["invite_code"] == "ClosedDtcClub42"
    assert saved_json["skipped"][0]["join_recommendation"] == "SKIP"

    md_text = out_md.read_text(encoding="utf-8")
    assert "## 1. Открытые чаты для изолированного RO-скрапера (AUTO_JOIN_RO)" in md_text
    assert "## 2. Каналы с комментариями / discussion (сиды графа)" in md_text
    assert "## 3. Полузакрытые и приватные инвайт-ссылки (MANUAL_INVITE_REVIEW)" in md_text
    assert "appgrowth_chat" in md_text
    assert "revenuecat_notes" in md_text
    assert "ClosedDtcClub42" in md_text
    assert "CreatorOS" not in md_text
    assert "MAX_RO_JOINS_PER_DAY = 5" in md_text
