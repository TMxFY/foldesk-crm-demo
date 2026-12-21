from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
from telethon.tl.types import User, UserStatusOffline, UserStatusRecently

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from leadgen import (
    b2c_group_bandit,
    b2c_news_founders,
    tg_b2c_audit,
    tg_channel_graph,
    tg_enrich_leads,
    tg_llm_qualify,
    tg_scrape_posters,
)


def test_bandit_yield_cooldown_and_golden_rotation(tmp_path: Path) -> None:
    yield_path = tmp_path / "b2c_group_yield.json"
    cursor_path = tmp_path / "cursor.json"
    now = 1_800_000_000.0

    # 1. Dead chat dries out after 4 zero runs -> enters 14d cooldown
    for i in range(4):
        b2c_group_bandit.record_group_run_outcomes(
            yield_path,
            scanned_groups=["@dead_chat", "apple_developer_news", "ecom_founders"],
            raw_by_group={"dead_chat": 10, "apple_developer_news": 20, "ecom_founders": 12},
            qualified_by_group={"apple_developer_news": 1},
            approved_by_group={"apple_developer_news": 1},
            now_ts=now + i * 3600.0,
        )

    st = b2c_group_bandit.load_group_yield_state(yield_path)
    assert st["groups"]["dead_chat"]["zero_streak"] == 4
    assert st["groups"]["dead_chat"]["cooldown_until"] > now + 10 * 86400.0
    assert st["groups"]["apple_developer_news"]["zero_streak"] == 0
    assert st["groups"]["apple_developer_news"]["approved_total"] == 4

    # 2. Priority window keeps golden chats first, excludes cooled dead_chat, rotates explore
    picked, golden = b2c_group_bandit.select_prioritized_groups_window(
        ["dead_chat", "explore_a", "explore_b", "apple_developer_news", "explore_c", "explore_d"],
        state_path=yield_path,
        cursor_path=cursor_path,
        window_size=3,
        golden_slots=2,
        now_ts=now + 4 * 3600.0,
    )
    assert golden == ["apple_developer_news"]
    assert "dead_chat" not in picked
    assert picked[0] == "apple_developer_news"
    assert len(picked) == 3

    # 3. Productive hit resets cooldown cleanly
    b2c_group_bandit.record_group_run_outcomes(
        yield_path,
        scanned_groups=["dead_chat"],
        raw_by_group={"dead_chat": 5},
        qualified_by_group={"dead_chat": 1},
        approved_by_group={},
        now_ts=now + 5 * 3600.0,
    )
    st_after = b2c_group_bandit.load_group_yield_state(yield_path)
    assert st_after["groups"]["dead_chat"]["zero_streak"] == 0
    assert st_after["groups"]["dead_chat"]["cooldown_until"] == 0.0


def test_snowball_chat_filtering_mentions_and_daily_promotion_cap(tmp_path: Path) -> None:
    assert b2c_group_bandit.is_b2c_promotable_chat(
        "ios_app_founders",
        title="iOS & AI Mobile App Founders",
        about="Growth, App Store retention, TikTok Reels UA",
        participants_count=4200,
    )
    assert not b2c_group_bandit.is_b2c_promotable_chat("vibevo_chat", title="Founders chat", participants_count=2000)
    assert not b2c_group_bandit.is_b2c_promotable_chat("sellermp_wb", title="WB sellers", participants_count=3000)
    assert not b2c_group_bandit.is_b2c_promotable_chat("tiny_bot", title="AI App", participants_count=500)
    assert not b2c_group_bandit.is_b2c_promotable_chat("tiny_chat", title="AI App", participants_count=90)
    assert not b2c_group_bandit.is_b2c_promotable_chat("ofm_whales", title="OFM agencies", participants_count=1200)

    mentions = b2c_group_bandit.extract_b2c_chat_mentions_from_rows(
        [
            {
                "username": "dmitrii_polushin",
                "bio": "Co-founder along.ae | канал @alongapps | write founder@along.ae",
                "sample": "Join t.me/mobile_growth_club and @helper_bot and @apple_developer_news",
            }
        ],
        existing_groups=["apple_developer_news"],
    )
    assert "alongapps" in mentions
    assert "mobile_growth_club" in mentions
    assert "apple_developer_news" not in mentions
    assert "along" not in mentions  # must not parse email domain
    assert "helper_bot" not in mentions

    candidates = [
        {"username": f"b2c_chat_{i}", "title": "Consumer AI App Founders", "participants_count": 1500}
        for i in range(8)
    ]
    candidates.append({"username": "bad_smm_agency", "title": "SMM Agency Network", "participants_count": 1500})

    promoted = b2c_group_bandit.promote_discovered_b2c_chats(
        tmp_path,
        candidates=candidates,
        existing_groups=["b2c_chat_0"],
        max_new_per_day=3,
        max_total=10,
        now_ts=1_800_000_000.0,
    )
    assert promoted == ["b2c_chat_1", "b2c_chat_2", "b2c_chat_3"]
    assert b2c_group_bandit.load_dynamic_b2c_groups(tmp_path) == ["b2c_chat_1", "b2c_chat_2", "b2c_chat_3"]
    seed_lines = (tmp_path / "discovered_graph_seeds.txt").read_text(encoding="utf-8").splitlines()
    assert set(promoted).issubset(set(seed_lines))


def test_scrape_group_chunked_backfill_preserves_forward_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_scrape_posters, "ENTITY_CACHE_PATH", str(tmp_path / "ec.json"))
    recent_online = UserStatusRecently()

    fwd_user = User(id=101, access_hash=11, username="fwd_founder", first_name="Alex", last_name="Forward", bot=False, deleted=False, status=recent_online, premium=True, verified=False)
    old_user = User(id=202, access_hash=22, username="hist_founder", first_name="Mia", last_name="History", bot=False, deleted=False, status=recent_online, premium=False, verified=False)

    now_dt = datetime.now(timezone.utc)
    fwd_msgs = [SimpleNamespace(id=505, sender_id=101, from_id=None, post=False, sender=fwd_user, date=now_dt - timedelta(hours=1), message="Scaling our iOS fitness app with TikTok UGC")]
    hist_msgs = [SimpleNamespace(id=450, sender_id=202, from_id=None, post=False, sender=old_user, date=now_dt - timedelta(days=5), message="Founder of AI habit app at myhabit.app")]

    class _FakeClient:
        async def get_entity(self, group):
            return SimpleNamespace(id=999, access_hash=9, username=group, title="Founders Chat", megagroup=True)

        async def iter_messages(self, entity, *, min_id=0, max_id=0, limit=100, reverse=False):
            if min_id:
                for m in fwd_msgs:
                    if m.id > min_id:
                        yield m
            elif max_id:
                for m in hist_msgs:
                    if m.id < max_id:
                        yield m

        async def iter_participants(self, entity, limit=100):
            return
            yield  # pragma: no cover

        async def __call__(self, req):
            uid = int(req.id.user_id if hasattr(req.id, "user_id") else req.id)
            uobj = fwd_user if uid == 101 else old_user
            return SimpleNamespace(
                full_user=SimpleNamespace(
                    about=f"Founder of {uobj.username}.app",
                    personal_channel_id=None,
                    personal_chat_id=None,
                ),
                users=[uobj],
                chats=[],
            )

    cursors = {"founders_chat": 500}
    out_file = tmp_path / "out.jsonl"
    with open(out_file, "w", encoding="utf-8") as fh:
        rows = asyncio.run(
            tg_scrape_posters.scrape_group(
                _FakeClient(),
                "founders_chat",
                msg_limit=50,
                delay=0.0,
                fh=fh,
                exclude_paths=[],
                mode="hybrid",
                entity_cache={},
                profile_cache={},
                cursors=cursors,
                days_back=180,
                max_last_seen_days=7,
                backfill_chunk_msgs=5,
            )
        )

    usernames = {r["username"] for r in rows}
    assert usernames == {"fwd_founder", "hist_founder"}
    # Forward cursor MUST advance to 505 and NEVER regress to 450
    assert cursors["founders_chat"] == 505
    # Backfill cursor tracks min older ID and marks done when chunk < 5
    assert cursors["founders_chat__backfill_max_id"] == 450
    assert cursors["founders_chat__backfill_done"] is True


def test_deterministic_and_llm_second_pass_b2c_audit(tmp_path: Path) -> None:
    quarantine_path = tmp_path / "quarantine.jsonl"
    candidates = [
        {"username": "dmitrii_polushin", "name": "Dmitrii Polushin", "role": "Founder", "bio": "Co-founder along.ae | Car Connect iOS app", "project": "Along.ae", "project_url": "https://along.ae"},
        {"username": "Marina_promo_vp", "name": "Marina", "role": "Marketing", "bio": "Affiliate manager @ V.Partners iGaming casino offers FTD", "project": "V.Partners"},
        {"username": "Henry9631", "name": "Henry", "role": "Trader", "bio": "Prop trader", "sample": "Passed The5ers evaluation phase, looking for MQL5 EA bot"},
        {"username": "wb_helper_mgr", "name": "Olga", "role": "", "bio": "Менеджер кабинета WB и Ozon, настрою карточки под ключ"},
        {"username": "dev_1c_studio", "name": "Ivan", "role": "Founder", "bio": "Внедрение 1C, Битрикс24 и amoCRM для бизнеса"},
        {"username": "ambiguous_user", "name": "Sam", "role": "Founder", "bio": "Building software", "sample": "Hello"},
    ]

    def _mock_llm(chunk):
        out = []
        for r in chunk:
            if r["username"] == "dmitrii_polushin":
                out.append({"approve": True, "confidence": 92, "reason": "Consumer iOS app founder"})
            else:
                out.append({"approve": False, "confidence": 35, "reason": "Unclear product"})
        return out

    approved, rejected = tg_b2c_audit.audit_b2c_candidates(
        candidates,
        quarantine_path=quarantine_path,
        use_llm=True,
        llm_caller=_mock_llm,
    )
    assert [r["username"] for r in approved] == ["dmitrii_polushin"]
    rej_map = {r["username"]: r["audit_reason"] for r in rejected}
    assert rej_map["Marina_promo_vp"] == "deterministic:igaming_affiliate"
    assert rej_map["Henry9631"] == "deterministic:retail_trader_no_product"
    assert rej_map["wb_helper_mgr"] == "deterministic:fulfillment_or_mp_manager"
    assert rej_map["dev_1c_studio"] == "deterministic:pure_b2b_enterprise"
    assert rej_map["ambiguous_user"].startswith("llm:")
    assert quarantine_path.is_file() and len(quarantine_path.read_text(encoding="utf-8").splitlines()) == 5


def test_lead_view_and_founder_ddg_lookup_with_cache_and_captcha_guard(tmp_path: Path) -> None:
    row = {
        "name": "Pavel Durov",
        "username": "durov",
        "group": "apple_developer_news",
        "bio": "",
        "personal_channel": "Founder updates on consumer apps",
        "sample": "Scaling our mobile app UA via TikTok",
        "founder_evidence": "Founder of Example Consumer App (TechCrunch)",
        "source": "tg_groups",
    }
    view = tg_llm_qualify.lead_view(0, row)
    assert view["group"] == "apple_developer_news"
    assert view["personal_channel"].startswith("Founder updates")
    assert "Scaling our mobile app" in view["sample"]
    assert "TechCrunch" in view["founder_evidence"]

    assert tg_enrich_leads.should_run_founder_lookup(row) is True
    assert tg_enrich_leads.should_run_founder_lookup({**row, "bio": "x" * 70}) is False
    assert tg_enrich_leads.should_run_founder_lookup({**row, "project_url": "https://example.com"}) is False

    ddg_html = """
    <html><body>
      <div class="result">
        <a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Ffitspark.app%2Fabout">
          Timur Nurutdinov — Co-founder &amp; CEO at FitSpark App
        </a>
        <a class="result__snippet">Timur Nurutdinov built consumer AI fitness app FitSpark.</a>
      </div>
    </body></html>
    """
    calls = {"n": 0}

    def _ok_get(url, params=None, headers=None, timeout=6.0):
        calls["n"] += 1
        return SimpleNamespace(status_code=200, text=ddg_html)

    cache: dict = {}
    hit1 = tg_enrich_leads.lookup_founder_footprint_ddg("Timur Nurutdinov", "timur_n", cache=cache, http_get=_ok_get)
    hit2 = tg_enrich_leads.lookup_founder_footprint_ddg("Timur Nurutdinov", "timur_n", cache=cache, http_get=_ok_get)
    assert calls["n"] == 1
    assert hit1["project_url"] == "https://fitspark.app/about"
    assert "Co-founder" in hit1["founder_evidence"]
    assert hit2 == hit1

    # CAPTCHA or 429 must fail closed immediately
    def _captcha_get(url, params=None, headers=None, timeout=6.0):
        return SimpleNamespace(status_code=200, text="<html>Please solve g-recaptcha challenge-form</html>")

    blocked = tg_enrich_leads.lookup_founder_footprint_ddg("Another Founder", "af", cache={}, http_get=_captcha_get)
    assert blocked == {}


def test_b2c_news_founders_rss_identity_and_verified_resolution() -> None:
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Along Launches New Car Sync iOS App</title>
        <link>https://techcrunch.com/2026/12/17/along-car-sync/</link>
        <description>&lt;p&gt;Co-founder Dmitrii Polushin announced Along.ae iOS consumer app.&lt;/p&gt;</description>
      </item>
    </channel></rss>
    """
    parsed = b2c_news_founders.parse_rss_or_atom_xml(rss, feed_url="https://techcrunch.com/feed")
    assert len(parsed) == 1
    assert parsed[0]["title"] == "Along Launches New Car Sync iOS App"
    assert "Dmitrii Polushin" in parsed[0]["summary"]

    # Identity verification: Cyrillic <-> Latin + domain/project match passes, namesake fails!
    assert b2c_news_founders.matches_founder_identity(
        "Дмитрий Полушин",
        "Along.ae",
        "https://along.ae",
        "Dmitrii",
        "Polushin",
        "Co-founder along.ae | iOS apps",
        "dmitrii_polushin",
    )
    assert not b2c_news_founders.matches_founder_identity(
        "Dmitrii Polushin",
        "Along.ae",
        "https://along.ae",
        "Dmitrii",
        "Polushin",
        "Photographer in Lisbon",
        "dmitrii_photo",
    )
    assert not b2c_news_founders.matches_founder_identity(
        "Dmitrii Polushin",
        "Along.ae",
        "https://along.ae",
        "Ivan",
        "Ivanov",
        "Co-founder along.ae",
        "ivan_co",
    )

    now_dt = datetime.now(timezone.utc)
    active_status = UserStatusRecently()
    stale_status = UserStatusOffline(was_online=now_dt - timedelta(days=25))

    user_good = User(id=777, access_hash=71, username="dmitrii_polushin", first_name="Dmitrii", last_name="Polushin", bot=False, deleted=False, status=active_status, premium=True, verified=False)
    user_namesake = User(id=888, access_hash=81, username="dmitrii_random", first_name="Dmitrii", last_name="Polushin", bot=False, deleted=False, status=active_status, premium=False, verified=False)
    user_stale = User(id=999, access_hash=91, username="stale_founder", first_name="John", last_name="Doe", bot=False, deleted=False, status=stale_status, premium=False, verified=False)

    class _FakeNewsClient:
        async def get_entity(self, h):
            return {"stale_founder": user_stale, "dmitrii_polushin": user_good}[h.lstrip("@")]

        async def __call__(self, req):
            if hasattr(req, "q"):
                return SimpleNamespace(users=[user_namesake, user_good])
            req_id = getattr(req, "id", None)
            uid = int(getattr(req_id, "user_id", None) or getattr(req_id, "id", None) or req_id)
            bio_map = {
                777: "Co-founder along.ae | consumer iOS apps",
                888: "Love coffee & travel",
                999: "Founder of StaleApp",
            }
            return SimpleNamespace(full_user=SimpleNamespace(about=bio_map[uid]))

    extracted = b2c_news_founders.extract_b2c_founders_from_news(
        parsed,
        llm_caller=lambda chunk: [
            {
                "is_b2c": True,
                "project": "Along.ae",
                "project_url": "https://along.ae",
                "category": "SaaS / AI app",
                "founder_names": ["Дмитрий Полушин"],
                "tg_handles_in_text": ["@stale_founder"],
                "news_hook": "Along launched Car Sync iOS app",
                "why_b2c": "Consumer iOS car display utility app",
            }
        ],
    )
    resolved = asyncio.run(
        b2c_news_founders.resolve_verified_founders(
            _FakeNewsClient(),
            extracted,
            search_delay=0.0,
            http_get=lambda url, **kw: SimpleNamespace(status_code=200, text="<html></html>"),
        )
    )
    assert len(resolved) == 1
    assert resolved[0]["username"] == "dmitrii_polushin"
    assert resolved[0]["source"] == "b2c_news_founders"
    assert tg_enrich_leads.should_admit_for_enrich(resolved[0]) is True


def test_channel_graph_exports_promotable_b2c_chats(tmp_path: Path) -> None:
    export_path = tmp_path / "discovered_chats.jsonl"
    out_path = tmp_path / "graph_out.jsonl"
    state_path = tmp_path / "graph_seen.json"

    def _fake_web_posts(ch, lim):
        if ch == "ios_builders":
            return (
                {
                    "title": "iOS Mobile App Founders",
                    "about": "Mobile app founders, App Store growth & TikTok UGC",
                    "subscribers": 3400,
                    "username": "ios_builders",
                },
                ["Launching our fitness app -> dm @alex_fitness_founder"],
            )
        return (
            {
                "title": "B2B SMM Agency",
                "about": "SMM agency services",
                "subscribers": 1500,
                "username": "smm_agency_spam",
            },
            [],
        )

    asyncio.run(
        tg_channel_graph.crawl_channel_graph(
            client=None,
            seeds=["ios_builders", "smm_agency_spam"],
            depth=1,
            limit=10,
            state_path=str(state_path),
            output_path=str(out_path),
            delay=0.0,
            web_posts_fn=_fake_web_posts,
            probe_fn=lambda h: {"exists": True, "is_bot": False, "title": "Alex", "bio": "Founder FitApp"},
            export_b2c_chats_path=str(export_path),
        )
    )
    lines = [json.loads(line) for line in export_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [x["username"] for x in lines] == ["ios_builders"]
