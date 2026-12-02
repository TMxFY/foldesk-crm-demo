"""Focused tests for EN/Global/GCC TG chat expansion, multi-RO-session join isolation, junk filtering, and standout RU/EN vacancy scripts."""
from __future__ import annotations

import json
from pathlib import Path

from app.leadgen_settings import DEFAULT_GCC_TG_GROUPS, DEFAULT_LEADGEN_CONFIG, REMOVED_LEGACY_TG_GROUPS
from leadgen import job_reply, tg_catalog_discovery, tg_channel_graph
from leadgen.vps_autonomous_replenish import _build_assisted_vacancy_draft


def test_verified_en_gcc_ofm_tg_lists_and_legacy_exclusions() -> None:
    tg_groups_new = DEFAULT_LEADGEN_CONFIG["b2b"]["tg_groups_new"]
    for h in ("tondev_eng", "chat_affiliates", "hxfounder", "mmuaeng", "ai_founders_club", "saasfounders", "founders_chat"):
        assert h in tg_groups_new
    for removed in REMOVED_LEGACY_TG_GROUPS:
        assert removed not in {g.lower() for g in tg_groups_new}

    for h in ("uae_life_business_hub", "Dubai_business_elite", "SaudiBusinessCouncil", "dubaistartups", "dropshippingn"):
        assert h in DEFAULT_GCC_TG_GROUPS

    comment_channels = DEFAULT_LEADGEN_CONFIG["b2b"]["tg_comment_channels"]
    for h in ("miniappscenternews", "innmind", "exportecommerce", "vibevo_io", "AI_Agents0"):
        assert h in comment_channels

    assert "TipsyAgency" in DEFAULT_LEADGEN_CONFIG["b2b"]["ofm_tg_groups"]
    assert "affiliate_job" in DEFAULT_LEADGEN_CONFIG["vacancies"]["extra_chats"]

    # Verified channels prepended to graph seeds & curated pools while preserving baseline seeds
    assert "miniappscenternews" in tg_channel_graph.DEFAULT_GRAPH_SEED_CHANNELS[:25]
    assert "tondev_eng" in tg_catalog_discovery.CURATED_CHANNEL_POOL[:35]
    assert "uae_life_business_hub" in tg_catalog_discovery.CURATED_MENA_CHANNEL_POOL[:10]
    for h in tg_catalog_discovery.CURATED_CHANNEL_POOL:
        assert not tg_catalog_discovery._is_junk_channel(h), f"unexpected junk flag on {h}"
    for h in tg_catalog_discovery.CURATED_MENA_CHANNEL_POOL:
        assert not tg_catalog_discovery._is_junk_channel(h), f"unexpected junk flag on {h}"


def test_junk_filter_blocks_crypto_gambling_and_spam_handles() -> None:
    for bad in (
        "megabeteng",
        "slotcoin",
        "TonCocks",
        "CisChatCryptico",
        "taptopia_io",
        "bullrunton",
        "uaejobsnow",
        "jobs_uae",
        "emaratijob",
        "glavnyi_rostov",
        "privet_rostov_ru",
        "BullsBearsPro",
        "abilov_capital",
    ):
        assert tg_catalog_discovery._is_junk_channel(bad), f"expected junk: {bad}"

    for good in (
        "tondev_eng",
        "mmuaeng",
        "dubaistartups",
        "vibevo_io",
        "uae_life_business_hub",
        "SaudiBusinessCouncil",
        "affiliate_job",
    ):
        assert not tg_catalog_discovery._is_junk_channel(good), f"expected clean: {good}"


def test_multi_ro_session_join_ledger_isolates_daily_caps(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    joined_s1: list[str] = []
    joined_s2: list[str] = []

    res_s1 = tg_catalog_discovery.safe_join_public_groups(
        ["tondev_eng", "hxfounder", "mmuaeng"],
        state_dir=state_dir,
        join_fn=lambda h: joined_s1.append(h) or True,
        max_joins_per_day=2,
        session_key="signals_ro_1",
    )
    assert res_s1["effective_cap"] == 2
    assert res_s1["joined"] == ["tondev_eng", "hxfounder"]
    assert res_s1["remaining_quota"] == 0
    assert "mmuaeng" in res_s1["skipped"]

    # Second RO session gets its own independent daily slot on the same UTC day
    res_s2 = tg_catalog_discovery.safe_join_public_groups(
        ["mmuaeng", "dubaistartups", "vibevo_io"],
        state_dir=state_dir,
        join_fn=lambda h: joined_s2.append(h) or True,
        max_joins_per_day=2,
        session_key="signals_ro_2",
    )
    assert res_s2["effective_cap"] == 2
    assert res_s2["joined"] == ["mmuaeng", "dubaistartups"]
    assert res_s2["remaining_quota"] == 0
    assert "vibevo_io" in res_s2["skipped"]

    # First session remains capped at 0 remaining quota for max_joins_per_day=2
    res_s1_again = tg_catalog_discovery.safe_join_public_groups(
        ["vibevo_io"],
        state_dir=state_dir,
        join_fn=lambda h: True,
        max_joins_per_day=2,
        session_key="signals_ro_1",
    )
    assert res_s1_again["joined"] == []
    assert "vibevo_io" in res_s1_again["skipped"]

    # Default legacy session_key="" hard-caps at MAX_RO_JOINS_PER_DAY (10)
    res_default = tg_catalog_discovery.safe_join_public_groups(
        ["innmind", "ai_founders_club", "buyermedia"],
        state_dir=state_dir,
        join_fn=lambda h: True,
        max_joins_per_day=2,
    )
    assert res_default["joined"] == ["innmind", "ai_founders_club"]
    hard_cap = tg_catalog_discovery.safe_join_public_groups(
        [f"group_{i}" for i in range(12)],
        state_dir=tmp_path / "hard_cap_state",
        join_fn=lambda h: True,
        max_joins_per_day=25,
        session_key="signals_ro_fast",
    )
    assert hard_cap["effective_cap"] == 10
    assert len(hard_cap["joined"]) == 10
    assert len(hard_cap["skipped"]) == 2
    ledger = json.loads((state_dir / "ro_join_ledger.json").read_text(encoding="utf-8"))
    assert ledger["count"] == 2
    assert set(ledger["sessions"]["signals_ro_1"]["handles"]) == {"tondev_eng", "hxfounder"}
    assert set(ledger["sessions"]["signals_ro_2"]["handles"]) == {"mmuaeng", "dubaistartups"}


def test_standout_vacancy_script_ru_and_en_and_assisted_drafts() -> None:
    ru_vac = {
        "role": "AI-креатор для Reels",
        "why": "Ищут серийный выпуск AI UGC роликов + воронка в ManyChat",
        "pay": "120 000 руб",
        "contact": "@ru_founder",
        "layer": "AI-контент",
        "text": "Ищем AI-креатора для Reels и воронки в ManyChat @ru_founder",
    }
    ru_step1 = job_reply.build_default_step1(ru_vac)
    ru_f1, ru_f2 = job_reply.build_default_followups(ru_vac)
    assert not ru_step1.startswith("Добрый день!")
    assert "SoftUGC" in ru_step1
    assert "ManyChat" in ru_step1
    assert "аналитика" in ru_step1.lower()
    assert "лидген" in ru_step1.lower()
    assert "183,5" in ru_step1
    assert "3 конкретных хука" in ru_step1
    assert "$80" not in ru_step1
    assert "creatoros" not in (ru_step1 + ru_f1 + ru_f2).lower()
    assert "10–15 секунд" in ru_f1 and "$80–$100" in ru_f1
    assert not ru_f1.startswith("Добрый день! Возвращаюсь")

    en_vac = {
        "role": "UGC креатор для TikTok и Reels",
        "why": "Ищут креатора на поток для Shopify skincare бренда в США",
        "pay": "$3,000/mo",
        "contact": "@us_ecom_founder",
        "layer": "AI-контент",
        "src": "affiliate_job",
        "text": "Hiring a TikTok & Reels UGC creator for our Shopify skincare brand. Need 30+ short videos/month.",
    }
    assert job_reply._is_english_vacancy(en_vac) is True
    en_step1 = job_reply.build_default_step1(en_vac)
    en_f1, en_f2 = job_reply.build_default_followups(en_vac)
    en_prompt = job_reply.build_reply_prompt(en_vac, "SoftUGC cases")
    assert "SoftUGC" in en_step1
    assert "183.5M" in en_step1
    assert "3 concrete hook angles" in en_step1
    assert "$80" not in en_step1
    assert "10–15s" in en_f1 and "$80–$100" in en_f1
    assert "АНГЛИЙСКОМ" in en_prompt
    assert "creatoros" not in (en_step1 + en_f1 + en_f2 + en_prompt).lower()
    import re as _re
    assert not _re.search(r"[А-Яа-яЁё]", en_step1 + en_f1 + en_f2)

    en_mcp = job_reply.build_vacancy_mcp_lead(en_vac, {"text": en_step1, "followup_1": en_f1, "followup_2": en_f2})
    assert en_mcp is not None
    assert en_mcp["language"] == "en"

    assisted_ru = _build_assisted_vacancy_draft({"title": "AI UGC креатор", "company": "Acme"}, "ru")
    assisted_en = _build_assisted_vacancy_draft({"title": "AI UGC Creator", "company": "Acme"}, "en")
    assert not assisted_ru.startswith("Добрый день!")
    assert "3 конкретных хука" in assisted_ru
    assert not assisted_en.startswith("Hi! Saw your")
    assert "3 tailored hook angles" in assisted_en

    # Short RU vacancies loaded with English acronyms, URLs, @handles, and #hashtags stay RU
    ru_with_urls = {
        "role": "AI UGC Reels TikTok Shorts ManyChat",
        "text": "Нужен AI UGC Creator (TikTok/Reels/Shorts + ManyChat + Kling + ElevenLabs + Higgsfield), https://instagram.com/brandname",
    }
    ru_with_tags = {
        "role": "Reels / UGC креатор",
        "text": "Ищем в команду! https://www.youtube.com/watch?v=abcdefghijk https://instagram.com/brand_official #reels #ugc #tiktok #shorts @brand_manager",
    }
    assert job_reply._is_english_vacancy(ru_with_urls) is False
    assert job_reply._is_english_vacancy(ru_with_tags) is False


def test_cli_multi_session_safe_join_skips_missing_isolates_errors_and_dedups_dialogs(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import sqlite3
    import sys
    from types import SimpleNamespace

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    sess_dir = tmp_path / "scraper_sessions"
    sess_dir.mkdir(parents=True)
    s_broken = sess_dir / "signals_ro_1.session"
    s_ok1 = sess_dir / "signals_ro_2.session"
    s_ok2 = sess_dir / "signals_ro_3.session"
    s_missing = sess_dir / "signals_ro_missing.session"
    for sp in (s_broken, s_ok1, s_ok2):
        sqlite3.connect(sp).close()

    joined_by_session: dict[str, list[str]] = {}

    class FakeClient:
        def __init__(self, session_path: str, api_id: int, api_hash: str) -> None:
            self.session_path = str(session_path)
            self.session = SimpleNamespace(filename=self.session_path)
            self.disconnected = False

        async def connect(self) -> None:
            if "signals_ro_1" in self.session_path:
                raise RuntimeError("database is locked")

        async def is_user_authorized(self) -> bool:
            return True

        async def get_dialogs(self, limit: int = 200):
            if "signals_ro_2" in self.session_path:
                return [SimpleNamespace(entity=SimpleNamespace(username="already_in_s2"))]
            return []

        async def get_messages(self, _target: str, limit: int = 5):
            return []

        async def __call__(self, req):
            chan = str(getattr(req, "channel", ""))
            joined_by_session.setdefault(Path(self.session_path).stem, []).append(chan)
            return SimpleNamespace(chats=[SimpleNamespace(username=chan)])

        async def disconnect(self) -> None:
            self.disconnected = True

    class FakeJoinReq:
        def __init__(self, channel: str) -> None:
            self.channel = channel

    monkeypatch.setenv("TG_API_ID", "12345")
    monkeypatch.setenv("TG_API_HASH", "deadbeef")
    monkeypatch.setitem(sys.modules, "telethon", SimpleNamespace(TelegramClient=FakeClient))
    monkeypatch.setattr(tg_catalog_discovery, "JoinChannelRequest", FakeJoinReq)
    monkeypatch.setattr(
        tg_catalog_discovery,
        "discover_and_replenish_catalogs",
        lambda *_a, **_kw: {"discovered": [], "comment_channels": []},
    )

    rc = tg_catalog_discovery.main(
        [
            "--state-dir",
            str(state_dir),
            "--no-paid",
            "--safe-join",
            "--max-joins-per-day",
            "2",
            "--join-delay-sec",
            "0",
            "--sessions",
            ",".join(str(p) for p in (s_missing, s_broken, s_ok1, s_ok2)),
            "--handles",
            "already_in_s2,tondev_eng,hxfounder,mmuaeng,dubaistartups",
        ]
    )
    assert rc == 0
    assert not s_missing.exists()

    payload = json.loads(capsys.readouterr().out)
    sj = payload["safe_join"]
    assert sj["sessions_count"] == 3
    assert len(sj["errors"]) == 1
    assert sj["errors"][0]["session"] == "signals_ro_1"
    # s_ok1 skips already_in_s2 and joins tondev_eng + hxfounder;
    # s_ok2 skips already_in_s2 (cross-session dialog dedup) + s_ok1 joins, and joins mmuaeng + dubaistartups!
    assert joined_by_session["signals_ro_2"] == ["tondev_eng", "hxfounder"]
    assert joined_by_session["signals_ro_3"] == ["mmuaeng", "dubaistartups"]
    assert sj["joined"] == ["tondev_eng", "hxfounder", "mmuaeng", "dubaistartups"]

