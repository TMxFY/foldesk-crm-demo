from __future__ import annotations

from pathlib import Path
import sys

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from leadgen import supply_side, tg_llm_qualify


LEAKED_B2B_CASES: list[dict[str, str]] = [
    # Campaign #26 / #27 / #22 talking B2B leaks
    {
        "username": "sidorenko_vyacheslav",
        "company": "Урал-Софт",
        "project_url": "https://ur66.ru",
        "bio": "Веб-студия: создание сайтов под ключ, SEO и B2B SaaS разработка",
    },
    {
        "username": "SWIFT_BLOCKCHAIN",
        "company": "SWIFT BLOCKCHAIN",
        "bio": "B2B international payments, эквайринг 1.2% и регистрация компаний за рубежом",
    },
    {
        "username": "AI_Technology_avto",
        "company": "AI Technology",
        "bio": "Контент-завод и автопостинг рилс на базе ИИ для бизнеса",
    },
    {
        "username": "khanze",
        "name": "Anvar Khamidov",
        "bio": "Highload Systems Architect | B2B architecture and dev consulting",
    },
    {
        "username": "svkk_775",
        "name": "Saveliy",
        "project_url": "https://astreya.io",
        "bio": "GTM community & массовый ТГ аутрич под ключ | melioralab.io | @salesgeeks_bot",
    },
    {
        "username": "Natali_OutCharge",
        "company": "OutCharge",
        "bio": "B2B chargeback prevention SaaS for online merchants",
    },
    {
        "username": "strikanov",
        "company": "evaGroup",
        "project_url": "https://evahelp.ai",
        "bio": "Evahelp.ai — AI support agents for business + ColayApp team copilot",
    },
    {
        "username": "nate_herk",
        "company": "AI Automation Society",
        "project_url": "https://app.aiautomationsociety.ai",
        "bio": "Learn n8n workflows in our AI automation community & course",
    },
    # Marketing / SEO / PR / GTM / Fractional CMO / Relocation leaks
    {
        "username": "ev_lead",
        "company": "EV Agency",
        "project_url": "https://ev.agency",
        "bio": "Агентство B2B интернет-маркетинга",
    },
    {
        "username": "soltyk_seo",
        "company": "Soltyk",
        "project_url": "https://soltyk.ru",
        "bio": "Частный SEO-специалист, продвижение сайтов",
    },
    {
        "username": "approve_pr",
        "company": "apPRove",
        "bio": "PR агентство / публикация в СМИ и виза талантов",
    },
    {
        "username": "crossover_gtm",
        "company": "Crossover",
        "bio": "GTM-агентство для тех-стартапов",
    },
    {
        "username": "luis_growth",
        "project_url": "https://luishaberlin.com",
        "bio": "Growth Systems consultancy for B2B founders",
    },
    {
        "username": "softwarelead",
        "project_url": "https://SoftwareLead.pro",
        "bio": "Стратегический и продуктовый маркетинг | Fractional CMO",
    },
    {
        "username": "brand_advisor",
        "bio": "Развиваю бренды и маркетинговые команды как внешний CMO-консультант",
    },
    # Competitors / AI content factories / Trend trackers / Ad slot sellers
    {
        "username": "reels_boss",
        "company": "ReelsBoss",
        "project_url": "https://reels-boss.io",
        "bio": "20 вирусных роликов из одного видео на автопилоте",
    },
    {
        "username": "trend_watch",
        "company": "TrendWatch",
        "project_url": "https://trndwtch.com",
        "bio": "Viral Reels TikTok Trend Tracker for marketing teams",
    },
    {
        "username": "Ale_v2",
        "project_url": "https://mnogo-reels.ru",
        "bio": "Продажа рекламы в тг каналах и сетках",
    },
    # B2B Automation / 1C / CRM / Highload / Dev APIs / Resellers
    {
        "username": "proaibot",
        "project_url": "https://proaibot.ru",
        "bio": "Внедряем ИИ-сотрудники и ИИ-агенты для бизнеса под ключ",
    },
    {
        "username": "norma_ai",
        "project_url": "https://norma-assistant.ru",
        "bio": "ИИ-ассистент для бизнеса, интеграция с 1С и amoCRM",
    },
    {
        "username": "meraveli",
        "project_url": "https://meraveli.com",
        "bio": "Воркшоп по ИИ-автоматизации и внедрению RAG в компанию",
    },
    {
        "username": "fagazeAPI",
        "company": "Fagaze",
        "bio": "WhatsApp Business API & WhatsApp Business Platform for B2B",
    },
    {
        "username": "sergeonsamui",
        "company": "Publora",
        "project_url": "https://publora.com",
        "bio": "Social API connector for AI agents and dev teams",
    },
    {
        "username": "apikey_official7",
        "company": "APIKey",
        "project_url": "https://apikey.im",
        "bio": "API key reseller for AI developers",
    },
    {
        "username": "claude_dev_chat",
        "bio": "Founder of Claude Code & Agentic Engineering developer tools",
    },
    # B2B SaaS / Merchant tools / Ticketing / Video hosting / Appraisal
    {
        "username": "kinescope_biz",
        "company": "Kinescope",
        "project_url": "https://kinescope.com",
        "bio": "Video Hosting and Streaming Platform | Business",
    },
    {
        "username": "kontezza_ad",
        "company": "Kontezza",
        "project_url": "https://kontezza.com",
        "bio": "Ad platform for AI apps and publishers",
    },
    {
        "username": "ecombrain_saas",
        "company": "EcomBrain",
        "bio": "Analytics workspace for ecommerce teams",
    },
    {
        "username": "isinkov",
        "company": "Unicore",
        "project_url": "https://unicore.one",
        "bio": "Event ticketing SaaS platform for festival organizers",
    },
    {
        "username": "DmitryKrasavtsev",
        "project_url": "https://neocenka.ru",
        "bio": "Независимая оценка бизнеса и активов",
    },
    # Corporate merch / B2B mentors / Schools / VC warming / Offline local
    {
        "username": "pooblika_merch",
        "company": "Pooblika",
        "project_url": "https://pooblika.ru",
        "bio": "Корпоративный мерч и подарки для компаний",
    },
    {
        "username": "tocheno_sales",
        "project_url": "https://tocheno.ru",
        "bio": "Строим отделы продаж B2B под ключ",
    },
    {
        "username": "my_mentor",
        "project_url": "https://my-mentor.ru",
        "bio": "Наставник для предпринимателей и курсы для управленцев",
    },
    {
        "username": "blackspace_vc",
        "bio": "Warming VC GPs and fundraising consultant for startups",
    },
    {
        "username": "lotti_bcn",
        "project_url": "https://lotti.es",
        "bio": "Laundry service delivery in Barcelona",
    },
    {
        "username": "SergeyBabich",
        "company": "Colisium",
        "bio": "International Music Conference & forum organizer",
    },
    # iGaming / Gambling affiliate buyers
    {
        "username": "sophiesoho",
        "company": "Soho",
        "bio": "Hiring affiliate managers and media buyers for gambling and betting FTD offers",
    },
    {
        "username": "soho_raw_bio",
        "bio": "FTDs cooker in @sohoglobal | from @sohoglobal @sohoglobalru",
    },
    {
        "username": "lexximedia",
        "bio": "Ищем медиабайеров и арбитражников, льём трафик на гемблинг и беттинг офферы",
    },
    # Exact raw prod DB leak replays verified in #10
    {
        "username": "AI_Technology_avto",
        "company": "Apergrex",
        "url": "https://apergrex.ru",
        "note": "Почта support@apergrex.ru, @kontentzavodai, https://apergrex.ru , https://tecai.ru , https://t.me/apergrex",
    },
    {
        "username": "nastyaemotion",
        "bio": "развиваю бренды, маркетинговые команды и лидеров",
    },
    {
        "username": "IskanderSadykov",
        "bio": "13 лет в маркетинге онлайн-школ | Строю автоворонки и привожу трафик из Reels",
    },
    {
        "username": "fagazeAPI_raw",
        "bio": "Business Messaging & Automation Solutions 🚀 WhatsApp Business Platfor",
    },
    {
        "username": "fomingr_spb",
        "bio": "Продюсер | CEO компании vibe+, директор коллективов «Симфонические звери»",
    },
    # OFM guard
    {
        "username": "ofm_agency_leak",
        "company": "Velvet Management",
        "bio": "OnlyFans & Fanvue model management and chatter agency",
    },
]


GOLDEN_B2C_CASES: list[dict[str, str]] = [
    # Mobile apps / Consumer AI apps
    {
        "username": "calorie_founder",
        "company": "Calorie.ai",
        "project_url": "https://calorieai.io",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "AI calorie & macro tracker mobile app on iOS with 7,958 ratings ($9.99/mo)",
    },
    {
        "username": "ulitiy",
        "company": "ArtWorkout",
        "project_url": "https://artworkout.app",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "ArtWorkout — iOS drawing & learn-to-sketch subscription app",
    },
    {
        "username": "mozg_ai_team",
        "company": "MOZG AI",
        "category": "SaaS / AI app",
        "role": "Marketing",
        "their_angle": "Influencer & Affiliate Manager @ MOZG AI consumer AI learning app",
    },
    {
        "username": "slaydtop_ceo",
        "company": "SlaydTop",
        "project_url": "https://slaydtop.uz",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Consumer mobile presentation & study app for students",
    },
    {
        "username": "HealthHeroBot",
        "company": "HealthHero",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Daily habit & wellness tracker bot on Telegram ($7.99/mo)",
    },
    {
        "username": "tarot_tma",
        "company": "Personal Tarot readings",
        "category": "Медиа / контент",
        "role": "Founder",
        "bio": "Personal Tarot readings Telegram Mini App with Stars subscription",
    },
    {
        "username": "StalionRPGBot",
        "company": "Stalion AI",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Interactive AI fiction & story companion bot on Telegram ($12/mo)",
    },
    {
        "username": "momeditation_app",
        "company": "Momeditation",
        "project_url": "https://momeditation.app",
        "category": "SaaS / AI app",
        "role": "Marketing",
        "bio": "Guided meditation and sleep mobile subscription app",
    },
    {
        "username": "langx_founder",
        "company": "LangX",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Consumer language practice app for speaking fluency ($14.99/mo)",
    },
    {
        "username": "gita_path",
        "company": "Gita Path",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Daily mindfulness and wisdom consumer iOS app",
    },
    {
        "username": "healthailens",
        "company": "HealthAILens",
        "project_url": "https://healthailens.com",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "AI food & lab scan consumer health tracker app",
    },
    {
        "username": "monetor_co",
        "company": "Monetor",
        "project_url": "https://monetor.co",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Personal finance & AI expense tracker mobile app ($9.99/mo)",
    },
    {
        "username": "linguafusion",
        "company": "LinguaFUSION",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "AI language immersion app for iOS and Android",
    },
    # D2C / E-com
    {
        "username": "mattcooper_d2c",
        "company": "Mattcooperbites",
        "project_url": "https://mattcooperbites.com",
        "category": "E-com / D2C",
        "role": "Founder",
        "bio": "D2C high-protein snacks & consumer recipe brand",
    },
    {
        "username": "msl_paris",
        "company": "Maison Sarah Lavoine",
        "project_url": "https://maisonsarahlavoine.com",
        "category": "E-com / D2C",
        "role": "Marketing",
        "bio": "D2C luxury home decor & lifestyle retail brand",
    },
    {
        "username": "depology_growth",
        "company": "Depology",
        "project_url": "https://depology.com",
        "category": "E-com / D2C",
        "role": "Marketing",
        "bio": "D2C clinical skincare & serum brand running paid video ads",
    },
    {
        "username": "kopari_beauty",
        "company": "Kopari Beauty",
        "project_url": "https://koparibeauty.com",
        "category": "E-com / D2C",
        "role": "Marketing",
        "bio": "D2C coconut bodycare & beauty brand on Shopify",
    },
    {
        "username": "ocam_4x4",
        "company": "OCAM 4x4 Accessories",
        "project_url": "https://ocamindustries.com.au",
        "category": "E-com / D2C",
        "role": "Marketing",
        "bio": "D2C 4x4 off-road accessories e-commerce brand",
    },
    {
        "username": "cure_hydration",
        "company": "Cure Hydration",
        "project_url": "https://curehydration.com",
        "category": "E-com / D2C",
        "role": "Marketing",
        "bio": "D2C organic electrolyte hydration drink mix brand",
    },
    # Consumer Crypto / Wallets / TON / DEX / Prop Trading
    {
        "username": "walbi_growth",
        "company": "Walbi",
        "project_url": "https://walbi.com",
        "category": "Платёжки / финтех",
        "role": "Marketing",
        "bio": "Consumer AI crypto trading & wallet app",
    },
    {
        "username": "storm_trade",
        "company": "storm",
        "project_url": "https://storm.tg",
        "category": "DeFi / DEX",
        "role": "Marketing",
        "bio": "Perpetual futures DEX directly inside Telegram",
    },
    {
        "username": "imbawallet_bot",
        "company": "IMBA Wallet",
        "category": "Платёжки / финтех",
        "role": "Founder",
        "bio": "Consumer non-custodial TON crypto wallet bot in Telegram",
    },
    {
        "username": "xrocket_ton",
        "company": "xRocket",
        "project_url": "https://xrocket.exchange",
        "category": "CEX / биржа",
        "role": "Marketing",
        "bio": "Consumer TON crypto wallet, P2P & exchange inside Telegram",
    },
    {
        "username": "bfinance_app",
        "company": "BFinance",
        "project_url": "https://bfinance.app",
        "category": "Платёжки / финтех",
        "role": "Founder",
        "bio": "Consumer neobank & multi-currency personal finance app",
    },
    {
        "username": "wirex_growth",
        "company": "Wirex",
        "project_url": "https://wirex.onelink.me",
        "category": "Платёжки / финтех",
        "role": "Marketing",
        "bio": "Consumer crypto debit card & digital payments app",
    },
    {
        "username": "rebelsfunding",
        "company": "RebelsFunding",
        "project_url": "https://rebelsfunding.com",
        "category": "Проп трейдинг",
        "role": "Marketing",
        "bio": "Prop trading challenges & funded accounts for retail traders",
    },
    {
        "username": "holaprime",
        "company": "Hola Prime Prop",
        "project_url": "https://holaprime.com",
        "category": "Проп трейдинг",
        "role": "Marketing",
        "bio": "Global prop trading firm for retail forex & futures traders",
    },
    {
        "username": "fredtrading",
        "company": "Fredtrading",
        "category": "Проп трейдинг",
        "role": "Founder",
        "bio": "Retail trading education and prop challenge community",
    },
    {
        "username": "velox_trade",
        "company": "Velox",
        "project_url": "https://velox-trade.com",
        "category": "Проп трейдинг",
        "role": "Founder",
        "bio": "Retail trader execution & copy-trading app",
    },
    {
        "username": "avantir_ea",
        "company": "Avantir EA",
        "project_url": "https://avantirea.com",
        "category": "Проп трейдинг",
        "role": "Founder",
        "bio": "Automated trading algorithms for retail forex traders",
    },
    {
        "username": "denaria_fi",
        "company": "Denaria",
        "project_url": "https://denaria.finance",
        "category": "DeFi / DEX",
        "role": "Marketing",
        "bio": "Consumer perpetual DEX on Linea for retail traders",
    },
    {
        "username": "fluxor_dex",
        "company": "Fluxor DEX",
        "category": "DeFi / DEX",
        "role": "Founder",
        "bio": "Decentralized token swap & trading app",
    },
    {
        "username": "spreadterminal",
        "company": "spreadterminal",
        "project_url": "https://spreadterminal.io",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Crypto spread scanner & retail trader terminal ($49/mo)",
    },
    # Campaign #5 recoverable B2C leads (6 verified untouched B2C)
    {
        "username": "tom_boris",
        "company": "Placewave",
        "project_url": "https://placewave.pro",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "AI travel guide in Telegram with paid city itineraries",
    },
    {
        "username": "sh4dowlegend",
        "company": "TraderWars",
        "project_url": "https://traderwars.xyz",
        "category": "DeFi / DEX",
        "role": "Founder",
        "bio": "Hyperliquid social trading duels for retail traders",
    },
    {
        "username": "top_mexc",
        "company": "MEXC",
        "project_url": "https://mexc.com",
        "category": "CEX / биржа",
        "role": "Marketing",
        "bio": "BDM at MEXC global consumer crypto exchange",
    },
    {
        "username": "chloexie_kucoin",
        "company": "KuCoin",
        "project_url": "https://kucoin.com",
        "category": "CEX / биржа",
        "role": "Marketing",
        "bio": "BD Manager at KuCoin consumer crypto exchange",
    },
    {
        "username": "mdanassaif",
        "company": "Smooth Recorder",
        "project_url": "https://smoothrecorder.com",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Prosumer Mac screen recorder app ($9 one-time license)",
    },
    {
        "username": "akshatmittal",
        "company": "Volaren Inc",
        "project_url": "https://volaren.ai",
        "category": "SaaS / AI app",
        "role": "Founder",
        "bio": "Retail investor trading analytics & portfolio app",
    },
]


@pytest.mark.parametrize("row", LEAKED_B2B_CASES, ids=lambda r: r["username"])
def test_leaked_b2b_cases_are_deterministically_rejected(row: dict[str, str]) -> None:
    assert supply_side.b2b_or_ofm_reject_reason(row) != "", f"b2b_or_ofm_reject_reason missed {row}"
    assert supply_side.sniper_reject_reason(row) != "", f"sniper_reject_reason missed {row}"
    assert supply_side.whale_icp_reject_reason(row) != "", f"whale_icp_reject_reason missed {row}"


@pytest.mark.parametrize("row", GOLDEN_B2C_CASES, ids=lambda r: r["username"])
def test_golden_b2c_cases_pass_all_deterministic_filters(row: dict[str, str]) -> None:
    assert supply_side.b2b_or_ofm_reject_reason(row) == "", f"False positive b2b reject on {row}"
    assert supply_side.sniper_reject_reason(row) == "", f"False positive sniper reject on {row}"
    assert supply_side.whale_icp_reject_reason(row) == "", f"False positive whale reject on {row}"


def test_b2b_category_and_extra_fields_rejected() -> None:
    # Even if `category` looks consumer, `niche` / `lead_niche` / `who_is_summary` catches B2B leaks
    assert supply_side.b2b_or_ofm_reject_reason(
        {
            "company": "StealthCo",
            "category": "SaaS / AI app",
            "niche": "B2B Консалтинг",
            "bio": "Helping founders scale",
        }
    ) != ""
    assert supply_side.b2b_or_ofm_reject_reason(
        {
            "company": "HelperBot",
            "category": "SaaS / AI app",
            "who_is_summary": "Внедрение 1С и автоматизация отделов продаж B2B",
        }
    ) != ""


def test_gate_before_model_and_post_llm_guard_reject_b2b_and_keep_b2c(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("TYPESAFE_ENABLED", "0")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RELAYFAST_API_KEY", "test-key")
    monkeypatch.setattr(tg_llm_qualify, "API_KEY", "test-key")

    # Mix of obvious B2B leaks (caught in gate_before_model), disguised B2B (caught post-LLM), and golden B2C
    disguised_b2b = {
        "name": "Pavel",
        "username": "pavel_stealth",
        "bio": "Building automation systems https://stealthsys.example",
        "project": "StealthSys",
        "project_url": "https://stealthsys.example",
    }
    b2c_calorie = dict(GOLDEN_B2C_CASES[0])
    b2c_calorie["name"] = "Alex"
    b2c_calorie["has_monetization_signal"] = True

    b2c_walbi = dict(GOLDEN_B2C_CASES[19])
    b2c_walbi["name"] = "Maria"
    b2c_walbi["has_monetization_signal"] = True

    pre_gate_rows = [dict(r) for r in LEAKED_B2B_CASES[:8]] + [disguised_b2b, b2c_calorie, b2c_walbi]
    kept_pre, dropped_pre = tg_llm_qualify.gate_before_model(pre_gate_rows)
    assert len(dropped_pre) == 8
    assert [r["username"] for r in kept_pre] == ["pavel_stealth", "calorie_founder", "walbi_growth"]

    def _mock_llm(batch: list[dict]) -> list[dict]:
        assert [r["username"] for r in batch] == ["pavel_stealth", "calorie_founder", "walbi_growth"]
        return [
            {
                "is_lead": True,
                "icp_score": 90,
                "monetization": "subscription",
                "short_form_fit": True,
                "category": "SaaS / AI app",
                "role": "Founder",
                "project": "StealthSys",
                "project_url": "https://stealthsys.example",
                "what_they_do": "B2B chargeback prevention & merchant acquiring SaaS",
            },
            {
                "is_lead": True,
                "icp_score": 88,
                "monetization": "subscription",
                "short_form_fit": True,
                "category": "SaaS / AI app",
                "role": "Founder",
                "project": "Calorie.ai",
                "project_url": "https://calorieai.io",
                "what_they_do": "Consumer AI calorie tracker mobile app",
            },
            {
                "is_lead": True,
                "icp_score": 91,
                "monetization": "subscription",
                "short_form_fit": True,
                "category": "Платёжки / финтех",
                "role": "Marketing",
                "project": "Walbi",
                "project_url": "https://walbi.com",
                "what_they_do": "Consumer AI crypto trading & wallet app",
            },
        ]

    monkeypatch.setattr(tg_llm_qualify, "call_llm_retry", _mock_llm)
    quarantine: list[dict] = []
    qualified, dropped_count = tg_llm_qualify.qualify_loaded(
        pre_gate_rows,
        batch_size=10,
        quarantine_out=quarantine,
    )
    assert dropped_count == 9
    assert [r["username"] for r in qualified] == ["calorie_founder", "walbi_growth"]
    q_by_user = {q["username"]: q["quarantine_reason"] for q in quarantine}
    assert "b2b_reject" in q_by_user["pavel_stealth"] or "sniper_reject" in q_by_user["pavel_stealth"]


def test_tg_llm_qualify_system_prompt_is_strict_b2c_and_sacred_rules() -> None:
    prompt = tg_llm_qualify.SYSTEM_PROMPT
    prompt_low = prompt.lower()

    assert "SoftUGC" in prompt
    assert "creatoros" not in prompt_low
    assert "strict b2c-only" in prompt_low
    assert "b2b" in prompt_low
    assert "chargeback prevention" in prompt_low
    assert "n8n" in prompt_low
    assert "igaming" in prompt_low
    assert "seo/reels/performance marketing agencies buying white-label ugc" not in prompt_low

    for rel in ("leadgen/supply_side.py", "leadgen/tg_llm_qualify.py"):
        src = (WORKTREE_ROOT / rel).read_text(encoding="utf-8")
        assert "PYTEST_CURRENT_TEST" not in src
        assert "creatoros" not in src.lower()
