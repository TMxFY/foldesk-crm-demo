from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from leadgen import tg_llm_qualify, tg_scrape_posters


def test_stage1_new_anti_icp_hard_drops_and_commercial_preservation() -> None:
    # a) OFM / OnlyFans / OF VAs, chatters, account managers
    for text in (
        "Virtual Assistant for OnlyFans agency",
        "OF VA & Chatter looking for models",
        "Чаттер для OFM агентства, веду анкеты",
        "Account manager for OF agency creators",
        "OnlyFans OFM manager",
    ):
        dropped, reason = tg_scrape_posters.is_hard_dropped_profile(text)
        assert dropped is True, f"Expected hard drop for: {text}"
        assert reason == "hard_drop:ofm_va", f"Unexpected reason {reason} for: {text}"

    # Preposition "of" must NOT falsely trigger ofm_va
    assert tg_scrape_posters.is_hard_dropped_profile(
        "Founder of SaaS platform for virtual assistants https://vasaas.io"
    ) == (False, "")
    assert tg_scrape_posters.is_hard_dropped_profile(
        "Founder & CEO of AI startup https://myaistartup.io"
    )[0] is False

    # b) revshare / CPA-only without fixed budget
    for bio, sample in (
        ("Indie dev building iOS app", "Looking for UGC marketer on revshare only, no fixed fee"),
        ("Solo developer", "Ready to collaborate on revenue share, no retainer"),
        ("Ищем продвижение только за процент от продаж", ""),
        ("Маркетинг только по CPA only, без фикса", ""),
    ):
        dropped, reason = tg_scrape_posters.is_hard_dropped_profile(bio, sample)
        assert dropped is True, f"Expected revshare_cpa_only drop for: {bio} | {sample}"
        assert reason == "hard_drop:revshare_cpa_only"

    # Explicit paid budget + revshare bonus must NOT be dropped as revshare_cpa_only
    assert tg_scrape_posters.is_hard_dropped_profile(
        "Founder of SaaS https://coolsaas.io, budget $2,000/mo fixed + revshare bonus"
    ) == (False, "")

    # c) Freebie freelancers / Nigerian SMM & design profiles / zero budget hopefuls
    for bio, sample in (
        ("Nigerian freelance SMM & graphic designer, DM for work", ""),
        ("Lagos | Social media manager & video editor | open to work", ""),
        ("Abuja freelance designer", ""),
        ("Looking for free UGC promo, no budget", ""),
        ("Zero budget startup", "Anyone willing to work for free?"),
        ("", "Подскажите кто сделает ролики на халяву или бесплатно"),
    ):
        dropped, reason = tg_scrape_posters.is_hard_dropped_profile(bio, sample)
        assert dropped is True, f"Expected freebie_freelancer drop for: {bio} | {sample}"
        assert reason == "hard_drop:freebie_freelancer"

    # Commercial founders with own paid product/budget (including Lagos fintech or Russian SaaS with free trial) stay alive
    assert tg_scrape_posters.is_hard_dropped_profile(
        "Founder of MetricSaaS https://metricsaas.io, budget $2,000/mo, попробуйте наш сервис бесплатно"
    ) == (False, "")
    assert tg_scrape_posters.is_hard_dropped_profile(
        "Founder & CEO at PayFlow Lagos, B2B fintech platform https://payflow.ng ($3M raised)"
    ) == (False, "")


def test_score_tg_profile_signals_and_tier_guard() -> None:
    good = tg_scrape_posters.score_tg_profile_signals(
        first_name="Alex",
        last_name="Petrov",
        bio="Founder at MetricSaaS, B2B analytics for e-commerce",
        premium=True,
    )
    assert good["profile_green_flags"] == [
        "real_human_name",
        "tg_premium",
        "bio_not_caps",
        "bio_no_emoji",
    ]
    assert good["profile_quality_score"] >= 90
    assert good["avatar_visual_check_note"] == "check_no_lightning_fire_effects"

    # Empty bio is neutral (neither bio_not_caps nor bio_no_emoji, no CAPS penalty)
    empty_bio = tg_scrape_posters.score_tg_profile_signals(
        first_name="Igor",
        last_name="Sokolov",
        bio="",
        premium=True,
    )
    assert empty_bio["profile_green_flags"] == ["real_human_name", "tg_premium"]
    assert empty_bio["profile_quality_score"] >= 70

    # Spam / channel name + ALL CAPS + emojis -> low score, no green flags
    bad = tg_scrape_posters.score_tg_profile_signals(
        first_name="CRYPTO SIGNALS",
        last_name="OFFICIAL 24/7 🔥⚡🚀",
        bio="FOUNDER OF BEST WEB3 CHANNEL 🔥🚀💎",
        premium=False,
    )
    assert bad["profile_green_flags"] == []
    assert int(bad["profile_quality_score"]) < 30
    assert bad["avatar_visual_check_note"] == "check_no_lightning_fire_effects"

    # Non-human name heuristics: URL, ALL CAPS, brand words, >2 special/emoji chars
    for bad_first, bad_last in (
        ("", ""),
        ("Acme Agency", ""),
        ("Best Studio", "PR"),
        ("t.me/channel_promo", ""),
        ("ALEX", "IVANOV"),
        ("Alex 🔥⚡💎", "Dev"),
    ):
        res = tg_scrape_posters.score_tg_profile_signals(bad_first, bad_last, "Clean normal bio text", False)
        assert "real_human_name" not in res["profile_green_flags"], f"Unexpected real_human_name for {bad_first} {bad_last}"

    # Low profile_quality_score prevents promotion to tier1_whale when business signals are weak
    low_tier = tg_scrape_posters.classify_tier(
        "FOUNDER OF NEW WEB3 PROJECT 🔥🚀",
        "Founder",
        "",
        buyer_type="web3",
        profile_quality_score=int(bad["profile_quality_score"]),
    )
    assert low_tier == "tier2_mass"

    high_tier = tg_scrape_posters.classify_tier(
        "Founder at MetricSaaS https://metricsaas.io",
        "Founder",
        "",
        buyer_type="saas_b2b",
        profile_quality_score=int(good["profile_quality_score"]),
    )
    assert high_tier == "tier1_whale"


def test_scrape_group_days_back_filters_stale_naive_and_aware_senders_and_adds_profile_fields(
    tmp_path: Path,
) -> None:
    now_utc = datetime.now(timezone.utc)
    now_naive_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    msgs = [
        SimpleNamespace(
            id=101,
            date=now_utc - timedelta(days=5),
            sender_id=7001,
            message="Scaling B2B SaaS at https://freshapp.io",
            post=False,
            from_id=None,
            sender=SimpleNamespace(id=7001, username="fresh_founder", first_name="Alex", last_name="Kim", bot=False, deleted=False),
        ),
        SimpleNamespace(
            id=102,
            date=now_utc - timedelta(days=45),
            sender_id=7002,
            message="Old aware message outside 30d window",
            post=False,
            from_id=None,
            sender=SimpleNamespace(id=7002, username="stale_aware", first_name="Old", last_name="Aware", bot=False, deleted=False),
        ),
        SimpleNamespace(
            id=103,
            date=now_naive_utc - timedelta(days=40),
            sender_id=7003,
            message="Old naive message outside 30d window",
            post=False,
            from_id=None,
            sender=SimpleNamespace(id=7003, username="stale_naive", first_name="Old", last_name="Naive", bot=False, deleted=False),
        ),
        SimpleNamespace(
            id=104,
            date=now_naive_utc - timedelta(days=2),
            sender_id=7004,
            message="Ищем UGC для бренда",
            post=False,
            from_id=None,
            sender=SimpleNamespace(id=7004, username="fresh_naive", first_name="Elena", last_name="Nova", bot=False, deleted=False),
        ),
        SimpleNamespace(
            id=105,
            date=now_utc - timedelta(days=50),
            sender_id=7004,
            message="Very old message from same active sender 7004",
            post=False,
            from_id=None,
            sender=SimpleNamespace(id=7004, username="fresh_naive", first_name="Elena", last_name="Nova", bot=False, deleted=False),
        ),
    ]

    full_user_calls: list[int] = []

    class FakeClient:
        async def get_entity(self, target):
            return SimpleNamespace(id=888, title="Founders Group")

        async def get_messages(self, entity, limit=10):
            return msgs

        async def __call__(self, req):
            if req.__class__.__name__ == "GetFullUserRequest":
                uid = int(req.id)
                full_user_calls.append(uid)
                profiles = {
                    7001: ("Alex", "Kim", "fresh_founder", "Founder of FreshApp https://freshapp.io", True),
                    7004: ("Elena", "Nova", "fresh_naive", "Co-Founder D2C brand https://elenabrand.ru", False),
                }
                if uid not in profiles:
                    raise AssertionError(f"Stale user {uid} should never be fetched")
                fn, ln, uname, about, prem = profiles[uid]
                return SimpleNamespace(
                    users=[SimpleNamespace(id=uid, username=uname, first_name=fn, last_name=ln, bot=False, deleted=False, verified=False, premium=prem)],
                    full_user=SimpleNamespace(about=about, personal_chat_id=None),
                )
            raise AssertionError(f"Unexpected call {req}")

    cursors: dict[str, int] = {}
    out_path = tmp_path / "scraped_days_back.jsonl"
    with out_path.open("w", encoding="utf-8") as fh:
        rows = asyncio.run(
            tg_scrape_posters.scrape_group(
                FakeClient(),
                "Founders Group",
                msg_limit=50,
                delay=0.0,
                fh=fh,
                exclude_paths=[],
                mode="posters",
                profile_cache={},
                cursors=cursors,
                days_back=30,
            )
        )

    assert sorted(full_user_calls) == [7001, 7004]
    assert [r["username"] for r in rows] == ["fresh_founder", "fresh_naive"]
    assert cursors["Founders Group"] == 105  # cursor advances past stale message IDs too

    row_alex = rows[0]
    assert row_alex["profile_green_flags"] == [
        "real_human_name",
        "tg_premium",
        "bio_not_caps",
        "bio_no_emoji",
    ]
    assert row_alex["profile_quality_score"] >= 90
    assert rows[1]["sample"] == "Ищем UGC для бренда"


def test_tg_llm_qualify_prompt_pricing_and_pre_gate_anti_icp(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = tg_llm_qualify.SYSTEM_PROMPT
    prompt_low = prompt.lower()

    # Sacred & legacy required markers preserved
    assert "SoftUGC" in prompt
    assert "creatoros" not in prompt_low
    assert "Large aesthetic, dental, dermatology, telehealth" in prompt
    assert "solopreneurs" in prompt_low
    assert "b2b sales agencies" in prompt_low

    # New pricing floors ($1,500 starter / 150k RUB and $2,000 target / 200k RUB)
    assert "$1,500" in prompt
    assert "150" in prompt
    assert "$2,000" in prompt
    assert "200" in prompt

    # Anti-ICP + 5 green flags + 4 mature buyer signals
    assert "revenue-share only" in prompt_low
    assert "ofm" in prompt_low
    assert "tg premium" in prompt_low
    assert "all caps" in prompt_low
    assert "lightning" in prompt_low
    assert "attempts" in prompt_low
    assert "fomo" in prompt_low

    # Pre-gate drops anti-ICP at $0 before LLM call
    monkeypatch.setenv("TYPESAFE_ENABLED", "0")
    monkeypatch.setenv("RELAYFAST_API_KEY", "dummy-key")
    monkeypatch.setattr(tg_llm_qualify, "API_KEY", "dummy-key")

    seen_batches: list[list[dict]] = []

    def _fake_llm(batch):
        seen_batches.append(batch)
        return [
            {
                "is_lead": True,
                "icp_score": 88,
                "monetization": "subscription",
                "short_form_fit": True,
                "category": "SaaS / AI app",
                "role": "Founder",
                "project": "MetricSaaS",
                "project_url": "https://metricsaas.io",
                "what_they_do": "B2B SaaS analytics with $2,000/mo marketing budget",
            }
            for _ in batch
        ]

    monkeypatch.setattr(tg_llm_qualify, "call_llm_retry", _fake_llm)

    rows = [
        {
            "name": "Jane Doe",
            "username": "ofm_chatter_va",
            "bio": "Virtual Assistant and Chatter for OnlyFans OFM agency",
            "project": "OFM Agency",
        },
        {
            "name": "Indie Sam",
            "username": "indie_revshare",
            "bio": "Indie dev building mobile app, looking for UGC on revshare only, no fixed fee",
            "project": "IndieApp",
        },
        {
            "name": "Chidi",
            "username": "lagos_smm",
            "bio": "Lagos freelance SMM & graphic designer, open to work",
            "project": "",
        },
        {
            "name": "Alex Petrov",
            "username": "alex_metricsaas",
            "bio": "Founder of MetricSaaS https://metricsaas.io ($2,000/mo marketing budget, running ads)",
            "project": "MetricSaaS",
            "project_url": "https://metricsaas.io",
            "profile_green_flags": ["real_human_name", "tg_premium", "bio_not_caps", "bio_no_emoji"],
            "profile_quality_score": 100,
            "premium": True,
        },
    ]

    quarantine: list[dict] = []
    kept, dropped = tg_llm_qualify.qualify_loaded(rows, batch_size=10, quarantine_out=quarantine)
    assert dropped == 3
    assert [r["username"] for r in kept] == ["alex_metricsaas"]
    assert len(seen_batches) == 1 and len(seen_batches[0]) == 1

    reasons = {q["username"]: q["quarantine_reason"] for q in quarantine}
    assert reasons["ofm_chatter_va"] == "pre_gate:hard_drop:ofm_va"
    assert reasons["indie_revshare"] == "pre_gate:hard_drop:revshare_cpa_only"
    assert reasons["lagos_smm"] == "pre_gate:hard_drop:freebie_freelancer"

    view = tg_llm_qualify.lead_view(0, rows[3])
    assert view["profile_green_flags"] == ["real_human_name", "tg_premium", "bio_not_caps", "bio_no_emoji"]
    assert view["profile_quality_score"] == 100
    assert view["premium"] is True


def test_calibration_30_false_negatives_rescued_and_false_positives_dropped(tmp_path: Path) -> None:
    # 1. Exact 6 False Negatives from Timofei's 30-lead calibration -> MUST PASS is_match(...) is True
    rescued_fn = [
        (
            "salesmaker",
            "",
            "Other",
            "Кто делает супер конвертящие видео под рекламу в формате клипов вконтакте?",
            "Винс | деньги и счастье | Передаю знания о деньгах и счастье\nКонсультации @salesmaker",
        ),
        (
            "chydowski",
            "Marketing // walbi.com — AI-agents for trading/ EmployUs.ai — AI-agents for your business",
            "Marketing",
            "Pro m4",
            "",
        ),
        (
            "CRMedia_11",
            "MB team , crypto live",
            "Project/Web3",
            "hey we are MB\n\nUK, DE, IT, FR\n\nDM plz",
            "",
        ),
        (
            "Anton Khomenok",
            "Маркетолог визионер | Блог: @a_khomenok | Трафик и маркетинг: @x6agency",
            "Marketing",
            "У меня через дипсик удалось взломать только",
            "",
        ),
        (
            "gabbok17",
            "Skedal.io - Tokenized Mobility",
            "Other",
            "Hey @oliviagenf \n\nMy goal is to run TikTok and Instagram accounts whose content is distributed to audiences in Côte d'Ivoire and Senegal",
            "",
        ),
        (
            "stelioskoul",
            "8 figures in ecom | Day trading | SMM Plug",
            "Trader",
            "I need need to set up a small phone farm 5-6 phones to all target USA (TikTok and Instagram). Where should I contact to get more info",
            "",
        ),
    ]
    for label, bio, role, msg, pc in rescued_fn:
        dropped, reason = tg_scrape_posters.is_hard_dropped_profile(bio, msg, pc)
        assert dropped is False, f"FN {label} unexpectedly hard-dropped: {reason}"
        assert tg_scrape_posters.is_match(bio, role, msg, personal_channel_text=pc) is True, (
            f"FN {label} failed is_match"
        )

    # Agency/MB and commercial Trader also pass even with empty msg, and bare domains extract cleanly
    assert tg_scrape_posters.extract_product_links(
        "Marketing // walbi.com — AI-agents for trading/ EmployUs.ai — AI-agents for your business"
    ) == ["walbi.com", "EmployUs.ai"]
    assert tg_scrape_posters.extract_product_links("Skedal.io - Tokenized Mobility") == ["Skedal.io"]
    assert tg_scrape_posters.extract_product_links("Contact t.me/foo x.com/bar gmail.com mail.ru yandex.ru") == []

    assert tg_scrape_posters.is_match("MB team , crypto live", "Project/Web3", "") is True
    assert tg_scrape_posters.is_match(
        "Маркетолог визионер | Блог: @a_khomenok | Трафик и маркетинг: @x6agency",
        "Marketing",
        "",
    ) is True
    assert tg_scrape_posters.is_match("8 figures in ecom | Day trading | SMM Plug", "Trader", "") is True
    assert tg_scrape_posters.classify_tier(
        "8 figures in ecom | Day trading | SMM Plug",
        "Trader",
        "I need need to set up a small phone farm 5-6 phones to all target USA (TikTok and Instagram).",
        intent_priority="high",
    ) == "tier1_whale"

    # 2. Exact 7 False Positives from Timofei's 30-lead calibration -> MUST BE DROPPED
    cut_fp = [
        (
            "IlyaSmart",
            "Founder and Product Creator in Serbinovy Consulting https://t.me/serbinovy",
            "Founder",
            "Подхватил диалог)",
            "",
            "hard_drop:relocation_consulting_offline",
        ),
        (
            "VeronikaBirman",
            "Entrepreneur, public figure, publicist, speaker, nomad. Owner & CEO of thebigocean.group : tourism, Maldives, yacht charters, MICE",
            "Founder",
            "А вдруг кому-нибудь нужно ООО в России с историей работы (4 года)... Можно управлять 100% удалённо.",
            "",
            "hard_drop:relocation_consulting_offline",
        ),
        (
            "denyamsk",
            "🇪🇸 Expert in Startup Relocation to Spain (DM me) | 🏦 Ex-Startup Founder | 👨‍💻 Software Engineer, Entrepreneur | 🍸 AI! Agents! e/acc!",
            "Founder",
            "Хорошая новость — 7 и 8 были праздники",
            "",
            "hard_drop:relocation_consulting_offline",
        ),
        (
            "Desanji",
            "",
            "Project/Web3",
            "👋 Всем привет! Я Владимир, маркетолог в tech и fintech. Строю маркетинг и воронки для AI-продуктов, SaaS и финансовых проектов",
            "Обучение по нейросетям 2026 | Миллионерами не сделаю но пользоваться нейронками научу.",
            "hard_drop:solo_consultant_course",
        ),
        (
            "maker38",
            "",
            "Marketing",
            "Здесь полезно разложить путь клиента на наблюдаемые переходы",
            "Дмитрий Комков | Kik — Рост бизнеса без хаоса | Канал Дмитрия Комкова о росте без хаоса: где между маркетингом, продажами и CRM теряются заявки",
            "hard_drop:solo_consultant_course",
        ),
        (
            "myselfkushal",
            "",
            "Unknown",
            "Hey folks! \n\nlaunched \n\nhttps://piyo.poko.video \n\nYour FREE TTS ALWAYS! To be paid by sponsors! A black friday gift from us!",
            "",
            "hard_drop:free_pet_project",
        ),
        (
            "Josephangelox",
            "Building NodeTheory.io | Remote iPhone rental",
            "Other",
            "https://www.sume.com/",
            "",
            "hard_drop:farm_infra_vendor",
        ),
    ]
    for label, bio, role, msg, pc, expected_reason in cut_fp:
        dropped, reason = tg_scrape_posters.is_hard_dropped_profile(bio, msg, pc)
        assert dropped is True, f"FP {label} was NOT hard-dropped"
        assert reason == expected_reason, f"FP {label} got {reason!r} instead of {expected_reason!r}"
        assert tg_scrape_posters.is_match(bio, role, msg, personal_channel_text=pc) is False, (
            f"FP {label} leaked through is_match"
        )

    # 3. Existing YES profiles from the 30-lead calibration MUST stay icp_match=True
    preserved_yes = [
        (
            "timgorshkov",
            "Основатель Orbo.ru и ex-CEO inSales.ru / Ментор ИТ-продуктов для малого бизнеса - детали в канале @timITmentor",
            "Founder",
            "",
            "",
        ),
        (
            "IskanderSadykov",
            "13 лет в маркетинге онлайн-школ | Строю автоворонки и привожу трафик из Reels | Кейс 150+ млн ₽ с воронки",
            "Marketing",
            "Всем привет! Подскажите, есть ли у кого подрядчики, кто льет в таргете WB или Ozon?",
            "",
        ),
        (
            "MynameisKLGR",
            "CEO @wishpotbot - вишлисты внутри тг 🎁 Сайт lvnai.ru | Рассказываю о нейро-девочках: t.me/+Tgn44s8aooFjODEy",
            "Founder",
            "🧠 LVN AI 2.0 - старт 12.12\nБазовый - 11 000 ₽",
            "",
        ),
        (
            "mhooke",
            "",
            "Founder",
            "Всем привет! Посоветуйте, пожалуйста, креативное агентство полного цикла. СММ стратег, growth marketing",
            "мИИнтол | Все про ИИ: инструменты и применение в бизнесе. Канал ведет - Мадина Хооке Co-founder Stories Lab",
        ),
        (
            "RamiGoma",
            "",
            "Unknown",
            "Всем привет. Ищу проффесионала для продвижения апки. Продукт сделали на славу. Нужна помощь в качественном трафике.",
            "",
        ),
        (
            "PsyArcus",
            "Founder Startups & Apps Collaboration community. 2nd acc: @eugeneustinovich LinkedIn: https://www.linkedin.com/in/ustinovichevgeny/",
            "Founder",
            "",
            "",
        ),
    ]
    for label, bio, role, msg, pc in preserved_yes:
        assert tg_scrape_posters.is_match(bio, role, msg, personal_channel_text=pc) is True, (
            f"YES profile {label} broke!"
        )

    # 4. Telethon 1.45.0 personal_channel_id attribute (without personal_chat_id) rescues empty-bio leads in scrape_group
    now_dt = datetime.now(timezone.utc)
    msgs = [
        SimpleNamespace(
            id=501,
            date=now_dt - timedelta(days=1),
            sender_id=8801,
            message="Обсуждаем юнит-экономику в канале",
            post=False,
            from_id=None,
            sender=SimpleNamespace(id=8801, username="d2c_leader", first_name="Sergei", last_name="Bush", bot=False, deleted=False),
        ),
    ]

    class FakeTelethon145Client:
        async def get_entity(self, target):
            if getattr(target, "channel_id", None) == 99002:
                return SimpleNamespace(id=99002, title="Лидер D2C бренда")
            return SimpleNamespace(id=778, title="CMO SEO")

        async def get_messages(self, entity, limit=10):
            if getattr(entity, "id", None) == 99002:
                return [SimpleNamespace(message="Строю бренд на https://dreamhair.ru — сыворотка против выпадения волос")]
            return msgs

        async def __call__(self, req):
            if req.__class__.__name__ == "GetFullUserRequest":
                return SimpleNamespace(
                    users=[SimpleNamespace(id=8801, username="d2c_leader", first_name="Sergei", last_name="Bush", bot=False, deleted=False, verified=False, premium=True)],
                    full_user=SimpleNamespace(about="", personal_channel_id=99002),
                )
            if req.__class__.__name__ == "GetFullChannelRequest":
                return SimpleNamespace(full_chat=SimpleNamespace(about="Строим компанию-лидера рынка D2C"))
            raise AssertionError(f"Unexpected request {req}")

    out_file = tmp_path / "telethon_145_pc.jsonl"
    with out_file.open("w", encoding="utf-8") as fh:
        scraped_rows = asyncio.run(
            tg_scrape_posters.scrape_group(
                FakeTelethon145Client(),
                "CMO SEO",
                msg_limit=20,
                delay=0.0,
                fh=fh,
                exclude_paths=[],
                mode="posters",
                profile_cache={},
                cursors={},
                days_back=30,
            )
        )
    assert len(scraped_rows) == 1
    assert scraped_rows[0]["username"] == "d2c_leader"
    assert "dreamhair.ru" in scraped_rows[0]["personal_channel"]
    assert scraped_rows[0]["icp_match"] is True

    # 5. Calibration anchors contract in tg_llm_qualify.SYSTEM_PROMPT
    assert "Calibration Few-Shot Anchors" in tg_llm_qualify.SYSTEM_PROMPT
    assert "revshare" not in tg_llm_qualify.SYSTEM_PROMPT.lower()
