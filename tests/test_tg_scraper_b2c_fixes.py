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


def test_verify_personal_tg_handles_live_preserves_telethon_scraped_tg_groups_user() -> None:
    web_calls: list[str] = []

    def _fail_web_probe(handle: str) -> dict[str, str]:
        web_calls.append(handle)
        return {"handle": handle, "kind": "missing"}

    rows = [
        {
            "source": "tg_groups",
            "lead_source": "tg_groups",
            "id": 280685198,
            "username": "DmitrySolovyev",
            "name": "Dmitry Solovyev",
        }
    ]
    out, stats = repl.verify_personal_tg_handles_live(
        rows,
        web_probe_fn=_fail_web_probe,
        use_web_first=True,
    )
    assert web_calls == []
    assert stats["bots_or_invalid_stripped"] == 0
    assert stats["verified_users"] == 1
    assert out[0]["username"] == "DmitrySolovyev"
    assert out[0]["telegram_user_id"] == 280685198
    assert out[0]["tg_handle_verified"] is True


def test_probe_tme_handle_web_missing_uses_short_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from types import SimpleNamespace
    from leadgen import tg_web_client

    cache_path = tmp_path / "tme_probe_cache.json"
    calls: list[str] = []

    def fake_http(url: str, *, timeout: float = 0.0, allow_redirects: bool = True):
        calls.append(url)
        if url.endswith("/temp_missing"):
            return SimpleNamespace(
                status_code=302,
                text="",
                headers={"Location": "https://telegram.org/"},
                is_redirect=True,
            )
        return SimpleNamespace(
            status_code=200,
            text='<div class="tgme_page_title">Live User</div><div class="tgme_page_extra">@live_user</div>',
            headers={},
            is_redirect=False,
        )

    assert tg_web_client.TME_MISSING_CACHE_TTL_SEC == 300
    m1 = tg_web_client.probe_tme_handle_web("temp_missing", http_get_fn=fake_http, cache_path=cache_path)
    assert m1["kind"] == "missing"
    assert m1["cached"] is False
    u1 = tg_web_client.probe_tme_handle_web("live_user", http_get_fn=fake_http, cache_path=cache_path)
    assert u1["kind"] == "user"
    assert u1["cached"] is False

    # Backdate both cache entries by 310s (> 300s missing TTL, < 7d user TTL)
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    past = time.time() - 310
    payload["temp_missing"]["ts"] = past
    payload["live_user"]["ts"] = past
    cache_path.write_text(json.dumps(payload), encoding="utf-8")

    m2 = tg_web_client.probe_tme_handle_web("temp_missing", http_get_fn=fake_http, cache_path=cache_path)
    u2 = tg_web_client.probe_tme_handle_web("live_user", http_get_fn=fake_http, cache_path=cache_path)
    assert m2["cached"] is False
    assert u2["cached"] is True
    assert sum(1 for c in calls if c.endswith("/temp_missing")) == 2
    assert sum(1 for c in calls if c.endswith("/live_user")) == 1


def test_supply_side_rejects_fulfillment_mp_manager_and_myageapp_spam() -> None:
    from leadgen.supply_side import is_supply_side

    assert is_supply_side("Фулфилмент в Москве для WB/Ozon") is True
    assert is_supply_side("Менеджер ВБ и Ozon, веду кабинеты") is True
    assert is_supply_side("Check out https://t.me/MyAgeApp?startapp=123") is True
    assert is_supply_side("Founder @novelia.app — AI story app") is False
    assert is_supply_side("SMM | AstrocoreVPN Бот – @astrocorvpn") is False


def test_extract_user_last_seen_and_7d_activity_filter() -> None:
    from datetime import datetime, timedelta, timezone
    from telethon.tl.types import (
        UserStatusEmpty,
        UserStatusLastMonth,
        UserStatusLastWeek,
        UserStatusOffline,
        UserStatusOnline,
        UserStatusRecently,
    )

    now_dt = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()

    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(SimpleNamespace(status=UserStatusOnline(expires=now_dt))),
        7,
        now_ts=now_ts,
    ) is True
    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(SimpleNamespace(status=UserStatusRecently())),
        7,
        now_ts=now_ts,
    ) is True
    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(SimpleNamespace(status=UserStatusLastWeek())),
        7,
        now_ts=now_ts,
    ) is True
    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(
            SimpleNamespace(status=UserStatusOffline(was_online=now_dt - timedelta(days=3)))
        ),
        7,
        now_ts=now_ts,
    ) is True
    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(
            SimpleNamespace(status=UserStatusOffline(was_online=now_dt - timedelta(days=6, hours=20)))
        ),
        7,
        now_ts=now_ts,
    ) is True

    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(
            SimpleNamespace(status=UserStatusOffline(was_online=now_dt - timedelta(days=8)))
        ),
        7,
        now_ts=now_ts,
    ) is False
    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(SimpleNamespace(status=UserStatusLastMonth())),
        7,
        now_ts=now_ts,
    ) is False
    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(SimpleNamespace(status=UserStatusEmpty())),
        7,
        now_ts=now_ts,
    ) is False
    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(SimpleNamespace(status=None)),
        7,
        now_ts=now_ts,
    ) is False
    assert scraper.is_user_active_within_days(
        scraper.extract_user_last_seen(SimpleNamespace(status=UserStatusLastMonth())),
        0,
        now_ts=now_ts,
    ) is True


def test_scrape_group_skips_inactive_users_before_get_full_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone
    from telethon.tl.types import (
        UserStatusLastMonth,
        UserStatusLastWeek,
        UserStatusOffline,
        UserStatusOnline,
        UserStatusRecently,
    )

    monkeypatch.setattr(scraper, "ENTITY_CACHE_PATH", str(tmp_path / "ec.json"))
    now_dt = datetime.now(timezone.utc)
    grp = _ChannelLike(5001, 6001, title="PropFirms", megagroup=True)

    users = [
        SimpleNamespace(id=101, username="active_online", first_name="A", last_name="", bot=False, deleted=False, verified=False, premium=True, status=UserStatusOnline(expires=now_dt)),
        SimpleNamespace(id=102, username="active_recent", first_name="B", last_name="", bot=False, deleted=False, verified=False, premium=False, status=UserStatusRecently()),
        SimpleNamespace(id=103, username="active_week", first_name="C", last_name="", bot=False, deleted=False, verified=False, premium=False, status=UserStatusLastWeek()),
        SimpleNamespace(id=104, username="active_2d", first_name="D", last_name="", bot=False, deleted=False, verified=False, premium=False, status=UserStatusOffline(was_online=now_dt - timedelta(days=2))),
        SimpleNamespace(id=105, username="stale_month", first_name="E", last_name="", bot=False, deleted=False, verified=False, premium=False, status=UserStatusLastMonth()),
        SimpleNamespace(id=106, username="stale_15d", first_name="F", last_name="", bot=False, deleted=False, verified=False, premium=False, status=UserStatusOffline(was_online=now_dt - timedelta(days=15))),
    ]
    user_map = {u.id: u for u in users}
    msgs = [
        SimpleNamespace(id=10 + idx, sender_id=u.id, sender=u, from_id=None, post=False, message=f"hi {u.username}", date=now_dt)
        for idx, u in enumerate(users)
    ]

    class FakeClient:
        def __init__(self) -> None:
            self.full_user_calls: list[int] = []

        async def get_entity(self, target):
            return grp

        async def iter_participants(self, entity, limit=100):
            for u in users:
                yield u

        async def get_messages(self, entity, limit=400):
            return msgs

        async def __call__(self, req):
            uid = int(req.id.user_id if hasattr(req.id, "user_id") else req.id)
            self.full_user_calls.append(uid)
            u = user_map[uid]
            return SimpleNamespace(
                users=[u],
                full_user=SimpleNamespace(about=f"Founder App {uid}", personal_channel_id=None, personal_chat_id=None),
            )

    client = FakeClient()
    out_file = tmp_path / "out.jsonl"
    with out_file.open("w", encoding="utf-8") as fh:
        rows = asyncio.run(
            scraper.scrape_group(
                client,
                "propfirms",
                msg_limit=100,
                delay=0.0,
                fh=fh,
                exclude_paths=[],
                mode="hybrid",
                member_limit=100,
                entity_cache={},
                profile_cache={},
                cursors={},
                max_last_seen_days=7,
            )
        )
    assert client.full_user_calls == [101, 102, 103, 104]
    assert [r["id"] for r in rows] == [101, 102, 103, 104]
    assert [r["last_seen_bucket"] for r in rows] == ["online", "recently", "last_week", "offline"]


def test_channel_graph_not_in_zero_roi_deprioritizable_veins() -> None:
    assert "channel_graph" not in repl.LEGACY_DEPRIORITIZABLE_VEINS


def test_compute_group_deadline_fair_share_and_explicit_cap() -> None:
    now = 1000.0
    overall = now + 180.0

    # Auto fair-share splits 180s across 10 groups -> 18s for group 1
    dl1 = scraper.compute_group_deadline(overall, remaining_groups=10, per_group_sec=0.0, now_mono=now)
    assert dl1 == pytest.approx(now + 18.0)

    # Unused time from fast group 1 (finished in 3s) rolls over to remaining 9 groups -> 177 / 9 = 19.6667s
    dl2 = scraper.compute_group_deadline(overall, remaining_groups=9, per_group_sec=0.0, now_mono=now + 3.0)
    assert dl2 == pytest.approx(now + 3.0 + 177.0 / 9.0)

    # Single remaining group gets full remaining overall deadline
    dl_last = scraper.compute_group_deadline(overall, remaining_groups=1, per_group_sec=0.0, now_mono=now + 50.0)
    assert dl_last == pytest.approx(overall)

    # Explicit per_group_sec caps each group and clamps to overall_deadline when less remains
    dl_exp = scraper.compute_group_deadline(overall, remaining_groups=10, per_group_sec=25.0, now_mono=now)
    assert dl_exp == pytest.approx(now + 25.0)
    dl_clamped = scraper.compute_group_deadline(overall, remaining_groups=2, per_group_sec=25.0, now_mono=overall - 10.0)
    assert dl_clamped == pytest.approx(overall)

    # Unlimited overall + explicit per_group_sec still enforces per-group cap
    assert scraper.compute_group_deadline(None, remaining_groups=5, per_group_sec=25.0, now_mono=now) == pytest.approx(now + 25.0)
    assert scraper.compute_group_deadline(None, remaining_groups=5, per_group_sec=0.0, now_mono=now) is None
