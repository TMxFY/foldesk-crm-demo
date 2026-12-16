from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError
from telethon.tl.types import InputPeerChannel

from leadgen import tg_scrape_posters as scraper
from leadgen import vps_autonomous_replenish as repl


class _ChannelLike:
    def __init__(
        self,
        cid: int,
        access_hash: int,
        *,
        title: str = "Channel",
        broadcast: bool = False,
        megagroup: bool = False,
    ) -> None:
        self.id = cid
        self.access_hash = access_hash
        self.title = title
        self.broadcast = broadcast
        self.megagroup = megagroup


def _make_flood_wait(seconds: int) -> FloodWaitError:
    err = FloodWaitError(request=None, capture=seconds)
    err.seconds = seconds
    return err


def test_resolve_entity_broadcast_linked_discussion_and_missing_linked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_path = tmp_path / "entity_cache.json"
    monkeypatch.setattr(scraper, "ENTITY_CACHE_PATH", str(cache_path))

    broadcast_with_disc = _ChannelLike(1001, 111, title="ASO RU", broadcast=True, megagroup=False)
    discussion_group = _ChannelLike(2001, 222, title="ASO RU Chat", broadcast=False, megagroup=True)
    broadcast_no_disc = _ChannelLike(1002, 333, title="News Only", broadcast=True, megagroup=False)

    class FakeClient:
        def __init__(self) -> None:
            self.entity_calls: list[str] = []
            self.full_calls: int = 0

        async def get_entity(self, target):
            self.entity_calls.append(str(target))
            if target == "aso_ru":
                return broadcast_with_disc
            if target == "news_only":
                return broadcast_no_disc
            raise ValueError(f"unexpected target {target}")

        async def __call__(self, req):
            self.full_calls += 1
            if req.channel is broadcast_with_disc:
                return SimpleNamespace(
                    full_chat=SimpleNamespace(linked_chat_id=2001),
                    chats=[broadcast_with_disc, discussion_group],
                )
            return SimpleNamespace(
                full_chat=SimpleNamespace(linked_chat_id=None),
                chats=[broadcast_no_disc],
            )

    client = FakeClient()
    entity_cache: dict = {}

    res = asyncio.run(
        scraper.resolve_entity(client, "aso_ru", entity_cache, session_key="phone_checker_2")
    )
    assert res is discussion_group
    assert "phone_checker_2::aso_ru" in entity_cache
    cached_entry = entity_cache["phone_checker_2::aso_ru"]
    assert cached_entry["channel_id"] == 2001
    assert cached_entry["access_hash"] == 222
    assert cached_entry["is_discussion"] is True
    assert cached_entry["source_channel"] == "aso_ru"

    # Second call uses per-session cache without hitting get_entity or GetFullChannelRequest
    res_cached = asyncio.run(
        scraper.resolve_entity(client, "aso_ru", entity_cache, session_key="phone_checker_2")
    )
    assert isinstance(res_cached, InputPeerChannel)
    assert res_cached.channel_id == 2001
    assert res_cached.access_hash == 222
    assert client.entity_calls == ["aso_ru"]
    assert client.full_calls == 1

    # Broadcast without linked discussion group returns None cleanly
    res_none = asyncio.run(
        scraper.resolve_entity(client, "news_only", entity_cache, session_key="phone_checker_2")
    )
    assert res_none is None
    assert "phone_checker_2::news_only" not in entity_cache


def test_resolve_entity_floodwait_guard_isolates_sessions_and_preserves_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "entity_cache.json"
    monkeypatch.setattr(scraper, "ENTITY_CACHE_PATH", str(cache_path))

    existing_group = _ChannelLike(5001, 555, title="Cached Group", megagroup=True)
    new_group_s2 = _ChannelLike(5002, 666, title="Fresh Group", megagroup=True)

    class FakeClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def get_entity(self, target):
            self.calls.append(str(target))
            if target == "flood_trigger":
                raise _make_flood_wait(3800)
            if target == "should_not_be_called_on_s1":
                return existing_group
            return new_group_s2

    client = FakeClient()
    entity_cache: dict = {
        "signals_ro::already_cached": {"channel_id": 5001, "access_hash": 555, "title": "Cached Group"},
    }

    # First uncached call hits 3800s FloodWait -> recorded in _resolve_flood_until
    r1 = asyncio.run(scraper.resolve_entity(client, "flood_trigger", entity_cache, session_key="signals_ro"))
    assert r1 is None
    assert entity_cache["_resolve_flood_until"]["signals_ro"] > 0

    # Second uncached call on signals_ro stops immediately without calling get_entity
    r2 = asyncio.run(
        scraper.resolve_entity(client, "should_not_be_called_on_s1", entity_cache, session_key="signals_ro")
    )
    assert r2 is None
    assert client.calls == ["flood_trigger"]

    # Cached entry on signals_ro STILL resolves to InputPeerChannel
    r_cached = asyncio.run(
        scraper.resolve_entity(client, "already_cached", entity_cache, session_key="signals_ro")
    )
    assert isinstance(r_cached, InputPeerChannel)
    assert r_cached.channel_id == 5001

    # Healthy second session phone_checker_2 resolves cleanly
    r_s2 = asyncio.run(
        scraper.resolve_entity(client, "fresh_b2c_group", entity_cache, session_key="phone_checker_2")
    )
    assert r_s2 is new_group_s2
    assert "phone_checker_2::fresh_b2c_group" in entity_cache
    assert client.calls == ["flood_trigger", "fresh_b2c_group"]


def test_resolve_entity_respects_resolve_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_path = tmp_path / "entity_cache.json"
    monkeypatch.setattr(scraper, "ENTITY_CACHE_PATH", str(cache_path))

    calls: list[str] = []

    class FakeClient:
        async def get_entity(self, target):
            calls.append(str(target))
            return _ChannelLike(7000 + len(calls), 800 + len(calls), title=str(target), megagroup=True)

    client = FakeClient()
    entity_cache: dict = {}
    budget = {"max": 2, "used": 0}

    assert asyncio.run(
        scraper.resolve_entity(client, "g1", entity_cache, session_key="s", resolve_budget=budget)
    ) is not None
    assert asyncio.run(
        scraper.resolve_entity(client, "g2", entity_cache, session_key="s", resolve_budget=budget)
    ) is not None
    assert asyncio.run(
        scraper.resolve_entity(client, "g3", entity_cache, session_key="s", resolve_budget=budget)
    ) is None
    assert calls == ["g1", "g2"]


def test_pick_healthy_ro_session_skips_floodwaited_session(tmp_path: Path) -> None:
    s1 = tmp_path / "signals_ro.session"
    s2 = tmp_path / "phone_checker_2.session"
    s1.write_text("s1", encoding="utf-8")
    s2.write_text("s2", encoding="utf-8")

    (tmp_path / "entity_cache.json").write_text(
        json.dumps({"_resolve_flood_until": {"signals_ro": 9999999999.0}}),
        encoding="utf-8",
    )

    picked = repl._pick_healthy_ro_session([s1, s2], tmp_path, preferred_idx=0)
    assert picked == s2


def test_pick_comment_channels_batch_prioritizes_configured_channels(tmp_path: Path) -> None:
    # Legacy discovered_comment_channels.txt should be bypassed when configured_channels are present
    (tmp_path / "discovered_comment_channels.txt").write_text(
        "legacy_b2b_1\nlegacy_b2b_2\n",
        encoding="utf-8",
    )
    batch1 = repl._pick_comment_channels_batch(
        tmp_path,
        excluded={"excluded_chan"},
        batch_size=2,
        configured_channels=["ASO_RU", "excluded_chan", "PRO_ASO", "sellermp"],
    )
    assert batch1 == ["ASO_RU", "PRO_ASO"]

    batch2 = repl._pick_comment_channels_batch(
        tmp_path,
        excluded={"excluded_chan"},
        batch_size=2,
        configured_channels=["ASO_RU", "excluded_chan", "PRO_ASO", "sellermp"],
    )
    assert batch2 == ["sellermp", "ASO_RU"]
