#!/usr/bin/env python3
"""Tests for SoftUGC v3 copy SSOT, RU formal 'vy' validator, Variant B bypass & prepare CLI."""
from __future__ import annotations

import json
from pathlib import Path

from app.db import connect, init_db
from app.leadgen_settings import DEFAULT_LEADGEN_CONFIG, get_leadgen_config, sync_leadgen_campaigns
from app.outreach import _is_ab_stratified_campaign, _render_step_text
from leadgen.outreach_copy import build_outreach_sequence, resolve_copy_profile
from leadgen.softugc_v3_copy import (
    _infer_buyer_type,
    build_v3_fallback_step1,
    build_v3_step2,
    build_v3_step3,
    generate_v3_sequence_for_lead,
    validate_ru_formal_vy,
    validate_v3_step1,
)


def test_ru_formal_vy_rejects_ty_and_allows_valid_cyrillic_words() -> None:
    for bad in (
        "Привет, Иван! Увидел твой проект и хочу подсказать идею?",
        "Привет! Ты крутишь трафик на приложение сейчас?",
        "Привет! Подскажи, как развиваешь бренд сейчас?",
        "Привет! Можешь глянуть кейсы по органике?",
        "Привет! Скинуть тебе подробности в чат?",
    ):
        ok, reason = validate_ru_formal_vy(bad)
        assert ok is False, f"Expected informal 'ты' rejection for: {bad!r}"
        assert "ты" in reason

    for good in (
        "Привет, Иван! Заметили активную рекламу вашего бренда. Вы уже тестировали органику с гарантией 2M Tier-1 просмотров в месяц?",
        "Привет! Вы получаете открытый дашборд, высокий охват, тысячи переходов и оплату за просмотры. Интересно посмотреть на кейсах?",
    ):
        ok, reason = validate_ru_formal_vy(good)
        assert ok is True, f"Unexpected false positive on {good!r}: {reason}"


def test_v3_step1_validator_enforces_all_softugc_v3_rules() -> None:
    good_en = (
        "Hey Sam, noticed HydraFuel has 4 active ads in Meta Ad Library. "
        "We layer 2M+ guaranteed Tier-1 organic views/mo across our own TikTok/Reels/Shorts "
        "network with no filming needed, so your Meta Pixel retargeting closes extra warm traffic. "
        "Would you be open to testing this as an extra acquisition layer alongside your paid ads?"
    )
    assert validate_v3_step1(good_en, lang="en") == (True, "")

    good_ru = (
        "Привет, Иван! Посмотрели ФинТех и вашу воронку привлечения. "
        "Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, "
        "гарантируем от 2M просмотров в месяц без съёмок и продакшена. "
        "Готовы протестировать это как дополнительный канал привлечения?"
    )
    assert validate_v3_step1(good_ru, lang="ru", allow_tier1=False) == (True, "")

    bad_cta = good_en.replace(
        "Would you be open to testing this as an extra acquisition layer alongside your paid ads?",
        "Worth exploring?",
    )
    bad_cases = [
        ("refund in step1", good_en.replace("Would you be open to testing this as an extra acquisition layer alongside your paid ads?", "Full refund if views miss?")),
        ("3 demo reels", good_en.replace("Would you be open to testing this as an extra acquisition layer alongside your paid ads?", "Want 3 demo reels for HydraFuel?")),
        ("url leak", good_en + " https://softugc.com"),
        ("em dash", good_en.replace(",", " —", 1)),
        ("fake flattery", "Hey Sam, love how HydraFuel looks! " + good_en[9:]),
        ("thin organic", "Hey Sam, your organic looks thin at HydraFuel. " + good_en[9:]),
        ("50%+ US", good_en.replace("Tier-1 organic views/mo", "views/mo (50%+ US)")),
        ("50-60% split", good_en.replace("Tier-1 organic views/mo", "views/mo (50-60% Tier-1)")),
        ("legacy 183.5M", good_en.replace("2M+", "183.5M")),
        ("weak worth exploring", bad_cta),
        ("weak open quick look", good_en.replace("Would you be open to testing this as an extra acquisition layer alongside your paid ads?", "Open to a quick look?")),
        ("weak worth quick look", good_en.replace("Would you be open to testing this as an extra acquisition layer alongside your paid ads?", "Worth a quick look?")),
        ("weak open exploring", good_en.replace("Would you be open to testing this as an extra acquisition layer alongside your paid ads?", "Open to exploring it?")),
        ("weak worth plugs in", good_en.replace("Would you be open to testing this as an extra acquisition layer alongside your paid ads?", "Worth seeing how this plugs in?")),
    ]
    for label, txt in bad_cases:
        ok, _ = validate_v3_step1(txt, lang="en")
        assert ok is False, f"Expected failure for {label}: {txt}"

    bad_ru_cases = [
        ("ru 50-60%", good_ru.replace("просмотров в месяц", "Tier-1 просмотров в месяц (50-60%)"), True),
        ("ru meta pixel", good_ru.replace("вашу воронку привлечения", "Meta Pixel на сайте"), True),
        ("ru retargeting", good_ru.replace("вашу воронку привлечения", "ретаргетинг на аудиторию"), True),
        ("ru clippers", good_ru.replace("и продакшена", "и клипперов"), True),
        ("ru calque", good_ru.replace("запускаем органический трафик", "накладываем 2M+ просмотров поверх вашей воронки"), True),
        ("ru weak cta", good_ru.replace("Готовы протестировать это как дополнительный канал привлечения?", "Интересно обсудить?"), True),
        ("ru tier1 disallowed", good_ru.replace("от 2M просмотров", "от 2M Tier-1 просмотров"), False),
    ]
    for label, txt, allow_t1 in bad_ru_cases:
        ok, _ = validate_v3_step1(txt, lang="ru", allow_tier1=allow_t1)
        assert ok is False, f"Expected RU failure for {label}: {txt}"


def test_fallbacks_and_step2_step3_across_branches_a_b_c_en_ru() -> None:
    dossier_a = {
        "site": {"ok": True, "domain": "hydra.co", "hero_offer": "Zero sugar hydration"},
        "pixels": {"meta_pixel": True},
        "meta_ads": {"active_ads_count": 5, "ad_angles": ["Stay hydrated daily"]},
        "app_store": {},
        "branch": "A",
    }
    dossier_b = {
        "site": {"ok": True, "domain": "fitpulse.app", "hero_offer": "AI workout coach"},
        "pixels": {"meta_pixel": False},
        "meta_ads": {"active_ads_count": 0, "ad_angles": []},
        "app_store": {"app_name": "FitPulse AI", "rating_count": 310},
        "branch": "B",
    }
    dossier_c = {
        "site": {"ok": True, "domain": "lumina.ai", "hero_offer": "Automated sales notes"},
        "pixels": {"meta_pixel": False},
        "meta_ads": {"active_ads_count": 0, "ad_angles": []},
        "app_store": {},
        "branch": "C",
    }

    for lang in ("en", "ru"):
        for br, dos in (("A", dossier_a), ("B", dossier_b), ("C", dossier_c)):
            lead = {
                "name": "Олег" if lang == "ru" else "Alex",
                "company": "TestBrand",
                "dossier": dos,
            }
            seq = generate_v3_sequence_for_lead(lead, lang=lang, use_llm=False)  # type: ignore[arg-type]
            assert seq["branch"] == br
            assert validate_v3_step1(seq["step1_text"], lang=lang) == (True, "")  # type: ignore[arg-type]
            if lang == "en":
                assert "Tier-1" in seq["step1_text"]
                assert "Tier-1" in seq["step2_text"]
                assert "Would you be open to testing" in seq["step1_text"]
            else:
                assert "клиппер" not in seq["step1_text"].lower()
                assert "клиппер" not in seq["step2_text"].lower()
                assert "meta pixel" not in seq["step1_text"].lower()
                assert "ретаргет" not in seq["step1_text"].lower()
            assert "50-60%" not in seq["step1_text"]
            assert "50-60%" not in seq["step2_text"]
            assert "50-60%" not in seq["step3_text"]
            assert "XPLabs" in seq["step2_text"]
            assert "$1,500" in seq["step3_text"] and "500K" in seq["step3_text"] and "30" in seq["step3_text"]
            if lang == "ru":
                assert validate_ru_formal_vy(seq["step1_text"]) == (True, "")
                assert validate_ru_formal_vy(seq["step2_text"]) == (True, "")
                assert validate_ru_formal_vy(seq["step3_text"]) == (True, "")

    # Ensure build_v3_fallback_step1 keeps "Meta Ads" capitalization
    ru_a = build_v3_fallback_step1({"name": "Иван", "company": "FinCo", "dossier": dossier_a}, lang="ru")
    assert "Meta" in ru_a


def test_outreach_copy_and_app_outreach_disable_variant_b_and_preserve_v3(tmp_path: Path) -> None:
    assert resolve_copy_profile("softugc_v3", language="en") == "softugc_v3"
    assert resolve_copy_profile("softugc_v3_ru", language="ru") == "softugc_v3_ru"
    seq = build_outreach_sequence(
        {"name": "Sam", "company": "AcmeApp", "website": "https://acme.app"},
        copy_profile="softugc_v3",
        language="en",
    )
    assert [s.delay_hours for s in seq.steps] == [0, 72, 96]
    assert seq.step3_image_url is None
    assert "doing me dirty" not in seq.step3_text.lower()

    # _is_ab_stratified_campaign must NEVER return True for softugc_v3 even on whale segment/name
    assert _is_ab_stratified_campaign({"name": "Whales EN — TG", "segment": "whale", "language": "en", "copy_profile": "softugc_v3"}) is False
    assert _is_ab_stratified_campaign({"name": "SoftUGC — Реанимация EN (TG)", "segment": "b2b", "language": "en", "copy_profile": "softugc_v3"}) is False

    # _render_step_text outputs softugc_v3 recipient step1_text verbatim without legacy upgrade
    step_ctx = {
        "template_text": "{first_touch}",
        "_campaign_meta": {"segment": "b2b", "language": "en", "copy_profile": "softugc_v3", "provider": "telegram"},
    }
    rec = {"step1_text": "Hey Sam, checked out AcmeApp. Want to see how this plugs in?", "company": "AcmeApp"}
    assert _render_step_text(step_ctx, 0, rec, campaign_name="SoftUGC — Реанимация EN (TG)") == rec["step1_text"]

    # sync_leadgen_campaigns preserves existing softugc_v3 copy_profile on target_campaign_tg
    db_path = tmp_path / "sync_preserve.db"
    conn = connect(db_path)
    init_db(conn)
    try:
        conn.execute(
            """
            INSERT INTO campaigns (id, name, daily_limit, status, leadgen_enabled, segment, language, copy_profile, created_at, updated_at)
            VALUES (27, 'SoftUGC — Реанимация EN (TG)', 20, 'paused', 1, 'b2b', 'en', 'softugc_v3', '2026-12-11T00:00:00', '2026-12-11T00:00:00')
            """
        )
        conn.execute(
            "INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at) VALUES (27, 1, 0, '{first_touch}', '2026-12-11T00:00:00')"
        )
        conn.execute(
            "INSERT INTO kv_settings (key, value, updated_at) VALUES ('leadgen_config', ?, '2026-12-11T00:00:00')",
            (json.dumps({"enabled": True, "b2b": {"enabled": True, "target_campaign_tg": "SoftUGC — Реанимация EN (TG)", "sources": {"meta_ads": True}}}),),
        )
        conn.commit()
        sync_leadgen_campaigns(conn)
        row = conn.execute("SELECT copy_profile FROM campaigns WHERE id = 27").fetchone()
        assert row["copy_profile"] == "softugc_v3"
    finally:
        conn.close()


def test_is_ab_stratified_bypasses_softugc_v3_even_with_ab_test_flag() -> None:
    for profile in ("softugc_v3", "softugc_v3_ru"):
        assert (
            _is_ab_stratified_campaign(
                {
                    "copy_profile": profile,
                    "custom_step_templates_json": json.dumps({"ab_test": True}),
                }
            )
            is False
        )


def test_validate_v3_step1_rejects_ru_refund_and_free_demo() -> None:
    clean_ru = (
        "Привет, Иван! Посмотрели ФинСервис и ваш текущий запуск. "
        "Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, "
        "гарантируем от 2M просмотров в месяц без съёмок и продакшена. "
        "Готовы протестировать это как дополнительный канал привлечения?"
    )
    ok_clean, reason_clean = validate_v3_step1(clean_ru, lang="ru")
    assert ok_clean is True, f"Clean RU message failed: {reason_clean}"

    bad_refund = (
        "Привет, Иван! Посмотрели ФинСервис и ваш текущий запуск. "
        "Мы в SoftUGC запускаем органический трафик через TikTok, Reels и Shorts, "
        "а если результата не будет, вернём деньги сразу. "
        "Готовы протестировать это как дополнительный канал привлечения?"
    )
    ok_refund, reason_refund = validate_v3_step1(bad_refund, lang="ru")
    assert ok_refund is False and "refund" in reason_refund.lower()

    bad_demo = (
        "Привет, Иван! Посмотрели ФинСервис и ваш текущий запуск. "
        "Мы в SoftUGC сделаем бесплатный ролик под ваш продукт и дадим 2M+ "
        "просмотров на нашей сетке без съёмок. "
        "Готовы протестировать это как дополнительный канал привлечения?"
    )
    ok_demo, reason_demo = validate_v3_step1(bad_demo, lang="ru")
    assert ok_demo is False and "demo" in reason_demo.lower()


def test_build_v3_fallback_step1_strips_www_dead_website() -> None:
    lead = {
        "name": "Alex",
        "company": "www.dead.io",
        "website": "https://dead.io",
        "dossier": {
            "branch": "C",
            "site": {"ok": False, "domain": "dead.io"},
            "pixels": {},
            "meta_ads": {},
            "app_store": {},
        },
    }
    en_msg = build_v3_fallback_step1(lead, lang="en")
    ru_msg = build_v3_fallback_step1(lead, lang="ru")
    assert "dead.io" not in en_msg.lower()
    assert "dead.io" not in ru_msg.lower()


def test_ru_agency_detection_and_rf_pixel_suppression() -> None:
    for agency_lead in (
        {"company": "Студия Пинкман", "website": "https://pinkman.ru", "dossier": {"site": {"hero_offer": "пинкман — ai-партнер по креативу и дизайну"}}},
        {"company": "TMG Agency", "website": "https://tmg-agency.ru", "dossier": {"site": {"hero_offer": "TMG Agency — креативное digital агентство"}}},
        {"company": "Таргетерия", "website": "https://targeteria.ru", "dossier": {"site": {"hero_offer": "Таргетерия – агентство диджитал-маркетинга"}}},
        {"company": "Kwow", "website": "https://kwow.agency", "dossier": {"site": {"domain": "kwow.agency"}}},
        {"company": "Seoslon", "website": "https://seoslon.com", "dossier": {"site": {"hero_offer": "SEO/GEO-продвижение сайта"}}},
    ):
        assert _infer_buyer_type(agency_lead) == "agency"
        seq_ag = generate_v3_sequence_for_lead({"name": "Юрий", **agency_lead}, lang="ru", use_llm=False)
        assert "под клиентские проекты" in seq_ag["step1_text"]
        assert "под ваших клиентов?" in seq_ag["step1_text"]
        assert "tier-1" not in seq_ag["step1_text"].lower()

    # SaaS built *for* agencies or robotics/collections startups must NOT be flagged as marketing agencies
    saas_for_ag = {"company": "AgencyFlow", "website": "https://agencyflow.io", "dossier": {"site": {"hero_offer": "CRM platform built for agencies"}}}
    assert _infer_buyer_type(saas_for_ag) == "buyer"
    non_mktg_tool = {"company": "Agency Tool Company", "website": "https://agencytool.com", "dossier": {"site": {"hero_offer": "Robotics infrastructure and fleet management software"}}}
    assert _infer_buyer_type(non_mktg_tool) == "buyer"
    collections_ai = {"company": "Callbook AI", "website": "https://callbook.ai", "dossier": {"site": {"hero_offer": "The AI collections agency"}}}
    assert _infer_buyer_type(collections_ai) == "buyer"

    rf_with_pixel = {
        "name": "Павел",
        "company": "Главная",
        "website": "https://tocheno.ru",
        "dossier": {
            "site": {"ok": True, "domain": "tocheno.ru", "hero_offer": "Меньше хаоса. Больше ясности."},
            "pixels": {"meta_pixel": True},
            "meta_ads": {"active_ads_count": 0},
            "app_store": {},
        },
    }
    seq_rf = generate_v3_sequence_for_lead(rf_with_pixel, lang="ru", use_llm=False)
    assert seq_rf["branch"] == "C"
    assert "Главная" not in seq_rf["step1_text"]
    assert "Tocheno" in seq_rf["step1_text"]
    assert "meta pixel" not in seq_rf["step1_text"].lower()
    assert "ретаргет" not in seq_rf["step1_text"].lower()
    assert "tier-1" not in seq_rf["step1_text"].lower()
    assert validate_v3_step1(seq_rf["step1_text"], lang="ru", allow_tier1=False) == (True, "")


def test_v3_fallback_and_validator_block_all_prod_tags_and_legacy_v2() -> None:
    from leadgen.softugc_v3_copy import has_v3_legacy_or_tag_violation

    # 1. All 6 real prod bio/tag/truncation leaks must produce clean, validated Step 1 without tags/emails/commands/roles/ty
    prod_tag_cases = [
        ("ru", {"name": "Андрей Apergrex", "company": "Apergrex", "note": "Почта support@apergrex.ru, @kontentzavodai, https://apergrex.ru"}, False),
        ("en", {"name": "Star Ninja Admin", "company": "Star Ninja", "their_angle": "Have an issue? Send us a message. @StarNinjaBot | Buy Stars, Pre"}, True),
        ("ru", {"name": "Тимофей", "company": "MOZG AI", "their_angle": "Influencer & Affiliate Manager @MOZG AI"}, False),
        ("ru", {"name": "Dady", "company": "Personal Tarot readings", "their_angle": "Сразу пишите вопрос. Управление подпиской по команде /menu в боте"}, False),
        ("ru", {"name": "Сергей", "company": "Fitmagazzine", "their_angle": "Проведу тебя за руку к идеальному телу: ТОПовое спортивное питание"}, False),
        ("en", {"name": "Sam", "company": "Roomvu", "their_angle": "Active Meta video ads (Learn more): 📸 For Real Estate Agents who"}, True),
    ]
    for lang, lead_row, allow_t1 in prod_tag_cases:
        msg = build_v3_fallback_step1(lead_row, lang=lang)  # type: ignore[arg-type]
        assert "@" not in msg, f"Found @ in {lead_row['company']}: {msg}"
        assert "почта" not in msg.lower(), f"Found Почта in {lead_row['company']}: {msg}"
        assert "/menu" not in msg.lower(), f"Found /menu in {lead_row['company']}: {msg}"
        assert "active meta video ads" not in msg.lower(), f"Found raw Meta Ads prefix: {msg}"
        assert "тебя" not in msg.lower(), f"Found informal 'тебя' in {lead_row['company']}: {msg}"
        assert not msg.endswith("Pre)."), f"Mid-word truncation survived: {msg}"
        ok, reason = validate_v3_step1(msg, lang=lang, allow_tier1=allow_t1)  # type: ignore[arg-type]
        assert ok is True, f"Fallback failed validation for {lead_row['company']}: {reason} -> {msg}"
        bad, bad_reason = has_v3_legacy_or_tag_violation(msg, step_order=1)
        assert bad is False, f"Unexpected violation {bad_reason} on {msg}"

    # 2. Legacy v2 SlaydTop copy, Step 2 500K-2M, Step 3 doing me dirty, @handles & emails must be rejected
    slaydtop_v2 = (
        "Hey, Saw SlaydTop. You're probably hitting the same wall most study-material apps hit. "
        "We run SoftUGC. 183.5M views in 90 days, no shoots, and traffic costs 13 to 40x less than standard clippers. "
        "Our owned account network ships 1 500+ reels/mo, 13-40x cheaper than standard clippers. Want to see 3 demo reels for SlaydTop?"
    )
    assert validate_v3_step1(slaydtop_v2, lang="en")[0] is False
    assert has_v3_legacy_or_tag_violation(slaydtop_v2, step_order=1)[0] is True
    assert has_v3_legacy_or_tag_violation("Hey, regarding last message, we could bring you 500K-2M reach to your targeted audience.", step_order=2)[0] is True
    assert has_v3_legacy_or_tag_violation("You’re doing me dirty mate... :(((", step_order=3)[0] is True
    assert has_v3_legacy_or_tag_violation("Привет, Андрей! Посмотрели Apergrex (@kontentzavodai).", step_order=1)[0] is True
    assert has_v3_legacy_or_tag_violation("Привет, Андрей! Посмотрели Apergrex (support@apergrex.ru).", step_order=1)[0] is True
    assert validate_v3_step1("Привет, Андрей! Посмотрели Apergrex (@kontentzavodai). Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, гарантируем от 2M просмотров в месяц. Готовы протестировать это как дополнительный канал привлечения?", lang="ru", allow_tier1=False)[0] is False
    assert validate_v3_step1("Hey, looked at Acme. At SoftUGC we deliver 2M+ guaranteed Tier-1 views/mo, reach support@acme.io. Would you be open to testing this as an extra acquisition layer?", lang="en")[0] is False

    # Clean v3 Step 2 & Step 3 must pass
    assert has_v3_legacy_or_tag_violation(build_v3_step2("en", brand="SlaydTop"), step_order=2) == (False, "")
    assert has_v3_legacy_or_tag_violation(build_v3_step3("en", brand="SlaydTop"), step_order=3) == (False, "")
    assert has_v3_legacy_or_tag_violation(build_v3_step2("ru", brand="Apergrex"), step_order=2) == (False, "")
    assert has_v3_legacy_or_tag_violation(build_v3_step3("ru", brand="Apergrex"), step_order=3) == (False, "")


def test_mcp_ingest_and_outreach_render_self_heal_v3_campaigns(tmp_path: Path) -> None:
    import pytest
    from app.mcp_server import call_mcp_tool_handler
    from app.outreach import create_campaign, import_campaign_csv, preview_outreach_batch

    conn = connect(tmp_path / "v3_ingest_guard.db")
    init_db(conn)
    try:
        camp_en = create_campaign(
            conn,
            name="SoftUGC — Реанимация EN (TG)",
            daily_limit=80,
            status="running",
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "{first_touch}"},
                {"step_order": 2, "delay_hours": 72, "template_text": "{followup_1}"},
                {"step_order": 3, "delay_hours": 96, "template_text": "{followup_2}"},
            ],
            leadgen_enabled=True,
            segment="b2b",
            language="en",
            copy_profile="softugc_v3",
        )
        camp_ru = create_campaign(
            conn,
            name="Whales RU — TG",
            daily_limit=40,
            status="running",
            steps=[
                {"step_order": 1, "delay_hours": 0, "template_text": "{first_touch}"},
                {"step_order": 2, "delay_hours": 72, "template_text": "{followup_1}"},
                {"step_order": 3, "delay_hours": 96, "template_text": "{followup_2}"},
            ],
            leadgen_enabled=True,
            segment="b2b",
            language="ru",
            copy_profile="softugc_v3_ru",
        )

        res_en = call_mcp_tool_handler(
            conn,
            "ingest_discovered_leads",
            {
                "campaign_id": int(camp_en["id"]),
                "enroll_in_campaign": True,
                "leads": [
                    {
                        "username": "mellow_founder_test",
                        "name": "Mike",
                        "company": "Mellow",
                        "website": "https://mellow.io",
                        "their_angle": "AI assistant for product teams",
                        "step1_text": "Hey, Saw Mellow. 183.5M views in 90 days, 13 to 40x less than standard clippers. Our owned account network ships 1 500+ reels/mo. Want to see 3 demo reels for Mellow?",
                        "step2_text": "Hey, regarding last message, we could bring you 500K-2M reach to your targeted audience.",
                        "step3_text": "You’re doing me dirty mate... :(((",
                    }
                ],
            },
        )
        assert res_en["enrolled_in_campaign"] == 1
        rec_en = conn.execute(
            "SELECT step1_text, step2_text, step3_text FROM campaign_recipients WHERE username = 'mellow_founder_test'"
        ).fetchone()
        assert rec_en is not None
        assert "183.5M" not in rec_en["step1_text"]
        assert "3 demo reels" not in rec_en["step1_text"].lower()
        assert "500K-2M" not in rec_en["step2_text"]
        assert "XPLabs" in rec_en["step2_text"]
        assert "doing me dirty" not in rec_en["step3_text"].lower()
        assert "$1,500" in rec_en["step3_text"]

        res_ru = call_mcp_tool_handler(
            conn,
            "ingest_discovered_leads",
            {
                "campaign_id": int(camp_ru["id"]),
                "enroll_in_campaign": True,
                "leads": [
                    {
                        "username": "apergrex_test",
                        "name": "Андрей",
                        "company": "Apergrex",
                        "website": "https://apergrex.ru",
                        "note": "Почта support@apergrex.ru, @kontentzavodai, https://apergrex.ru",
                        "step1_text": "Привет, Андрей! Посмотрели Apergrex (Почта support@apergrex.ru, @kontentzavodai,). Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, гарантируем от 2M просмотров в месяц. Готовы протестировать это как дополнительный канал привлечения?",
                    }
                ],
            },
        )
        assert res_ru["enrolled_in_campaign"] == 1
        rec_ru = conn.execute(
            "SELECT step1_text, step2_text, step3_text FROM campaign_recipients WHERE username = 'apergrex_test'"
        ).fetchone()
        assert rec_ru is not None
        assert "@" not in rec_ru["step1_text"]
        assert "почта" not in rec_ru["step1_text"].lower()
        assert validate_v3_step1(rec_ru["step1_text"], lang="ru", allow_tier1=False) == (True, "")

        # import_campaign_csv also guards softugc_v3 against legacy v2
        csv_payload = (
            "username,name,company,website,step1_text,step2_text,step3_text\n"
            '"slaydtop_import_test","Ali","SlaydTop","https://slaydtop.uz",'
            '"Hey, Saw SlaydTop. 183.5M views in 90 days. Want to see 3 demo reels for SlaydTop?",'
            '"500K-2M reach","You’re doing me dirty mate... :((("\n'
        )
        imp = import_campaign_csv(conn, int(camp_en["id"]), csv_payload)
        assert imp["imported"] == 1
        rec_imp = conn.execute(
            "SELECT step1_text, step2_text, step3_text FROM campaign_recipients WHERE username = 'slaydtop_import_test'"
        ).fetchone()
        assert "183.5M" not in rec_imp["step1_text"]
        assert "XPLabs" in rec_imp["step2_text"]
        assert "doing me dirty" not in rec_imp["step3_text"].lower()

        # _render_step_text last-line self-heal even if a dirty row already exists in DB
        dirty_rec = {
            "id": 999,
            "name": "Mike",
            "company": "Mellow",
            "step1_text": "Hey, Saw Mellow. 183.5M views in 90 days. Want to see 3 demo reels for Mellow?",
            "step2_text": "Hey, regarding last message, we could bring you 500K-2M reach to your targeted audience.",
            "step3_text": "You’re doing me dirty mate... :(((",
        }
        meta = {"segment": "b2b", "language": "en", "copy_profile": "softugc_v3", "provider": "telegram"}
        healed_s1 = _render_step_text({"template_text": "{first_touch}", "_campaign_meta": meta}, 0, dirty_rec, campaign_name="SoftUGC — Реанимация EN (TG)")
        healed_s2 = _render_step_text({"template_text": "{followup_1}", "_campaign_meta": meta}, 1, dirty_rec, campaign_name="SoftUGC — Реанимация EN (TG)")
        healed_s3 = _render_step_text({"template_text": "{followup_2}", "_campaign_meta": meta}, 2, dirty_rec, campaign_name="SoftUGC — Реанимация EN (TG)")
        assert "183.5M" not in healed_s1 and "3 demo reels" not in healed_s1.lower()
        assert "XPLabs" in healed_s2
        assert "$1,500" in healed_s3 and "doing me dirty" not in healed_s3.lower()

        # preview_outreach_batch Rule 5 catches raw legacy v2 row in DB
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, telegram_user_id, username, name, company,
                step1_text, current_step, status, created_at, updated_at
            ) VALUES (?, 888999, 'dirty_db_row', 'Mike', 'Mellow',
                      'Hey, Saw Mellow. 183.5M views in 90 days. Want to see 3 demo reels for Mellow?',
                      0, 'pending', '2026-12-16T10:00:00', '2026-12-16T10:00:00')
            """,
            (int(camp_en["id"]),),
        )
        conn.commit()
        prev = preview_outreach_batch(conn, int(camp_en["id"]), strict=False)
        assert any(v.get("code") == "legacy_v2_or_tag_leak_in_v3" for v in prev["violations"])
        with pytest.raises(ValueError):
            preview_outreach_batch(conn, int(camp_en["id"]), strict=True)

        # Clean step0 row and verify preview_outreach_batch catches dirty step2/step3 on in_progress row
        conn.execute("DELETE FROM campaign_recipients WHERE username = 'dirty_db_row'")
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, telegram_user_id, username, name, company,
                step1_text, step2_text, step3_text,
                current_step, status, last_sent_at, created_at, updated_at
            ) VALUES (?, 889000, 'mellow_inprog', 'Mike', 'Mellow',
                      'Hey, checked out what you are building at Mellow. Would you be open to testing this as an extra acquisition layer?',
                      'Hey, regarding last message, we could bring you 500K-2M reach to your targeted audience.',
                      'You’re doing me dirty mate... :(((',
                      1, 'in_progress', '2026-12-16T09:00:00', '2026-12-16T08:00:00', '2026-12-16T09:00:00')
            """,
            (int(camp_en["id"]),),
        )
        conn.commit()
        prev_fu = preview_outreach_batch(conn, int(camp_en["id"]), strict=False)
        assert any(
            v.get("code") == "legacy_v2_or_tag_leak_in_v3" and "Step 2" in str(v.get("message") or "")
            for v in prev_fu["violations"]
        )
        assert any(
            v.get("code") == "legacy_v2_or_tag_leak_in_v3" and "Step 3" in str(v.get("message") or "")
            for v in prev_fu["violations"]
        )

        # Validate legitimate cold email mention is NOT false-positived, while 183,5 млн and /catalog ARE caught
        from leadgen.softugc_v3_copy import has_v3_legacy_or_tag_violation

        legit_email_prose = (
            "Hey Alex, looked at Acme. At SoftUGC we layer 2M+ guaranteed Tier-1 organic views/mo so you can "
            "replace cold email with organic short-form video. Would you be open to testing this as an extra acquisition layer?"
        )
        assert validate_v3_step1(legit_email_prose, lang="en") == (True, "")
        assert has_v3_legacy_or_tag_violation("Запускаем 183,5 млн просмотров", step_order=1)[0] is True
        assert has_v3_legacy_or_tag_violation("Откройте /catalog в боте", step_order=1)[0] is True
    finally:
        conn.close()


def test_v3_brand_sanitization_strips_at_handles_and_emojis_across_all_steps() -> None:
    from leadgen.outreach_copy import build_outreach_sequence
    from leadgen.softugc_v3_copy import (
        build_v3_step2,
        build_v3_step3,
        has_v3_legacy_or_tag_violation,
    )

    seq = build_outreach_sequence(
        {
            "company": "Junheeth 🛠️🧑🏻‍💻 @junheeth",
            "name": "Junheeth",
            "category": "ai_saas",
            "language": "en",
        },
        copy_profile="softugc_v3",
        language="en",
        provider="telegram",
    )
    for step_idx, txt in enumerate((seq.step1_text, seq.step2_text, seq.step3_text), start=1):
        assert "Junheeth" in txt
        assert "@" not in txt
        assert "\u200d" not in txt
        assert has_v3_legacy_or_tag_violation(txt, step_order=step_idx) == (False, "")

    for lang_code in ("en", "ru"):
        for step_idx, fn in ((2, build_v3_step2), (3, build_v3_step3)):
            rendered = fn(lang_code, brand="Junheeth 🛠️🧑🏻‍💻 @junheeth")
            assert "Junheeth" in rendered
            assert "@" not in rendered
            assert "\u200d" not in rendered
            assert has_v3_legacy_or_tag_violation(rendered, step_order=step_idx) == (False, "")

    assert "@" not in build_v3_step2("en", brand="@junheeth")
    assert "@" not in build_v3_step3("en", brand="support@apergrex.ru")


def test_v3_followup_never_uses_person_name_as_brand_and_heals_svetik(tmp_path) -> None:
    from app.db import init_db
    from app.outreach import _render_step_text, create_campaign, preview_outreach_batch
    from leadgen.outreach_copy import build_outreach_sequence
    from leadgen.softugc_v3_copy import (
        _extract_dossier_summary_for_prompt,
        build_v3_step2,
        build_v3_step3,
        has_v3_legacy_or_tag_violation,
        is_person_name_not_brand,
    )

    # 1. Exact production regression (#2602 @kissblessing): extracts Svetik App from note and preserves first_name
    lead_2602 = {
        "name": "Дмитрий (Дмитрий Мирошников)",
        "company": "Дмитрий Мирошников",
        "note": "Заебал zoom? Попробуй svetik-app.ru ⚡⚡⚡",
        "language": "ru",
    }
    ctx = _extract_dossier_summary_for_prompt(lead_2602, lang="ru")
    assert ctx["first_name"] == "Дмитрий"
    assert ctx["brand"] == "Svetik App"

    seq_2602 = build_outreach_sequence(
        lead_2602,
        copy_profile="softugc_v3_ru",
        language="ru",
        provider="telegram",
    )
    assert "для Svetik App" in seq_2602.step2_text
    assert "для Svetik App" in seq_2602.step3_text
    assert "Дмитрий Мирошников" not in seq_2602.step2_text
    assert "Дмитрий Мирошников" not in seq_2602.step3_text
    assert has_v3_legacy_or_tag_violation(seq_2602.step2_text, step_order=2, lead_name=lead_2602["name"]) == (False, "")
    assert has_v3_legacy_or_tag_violation(seq_2602.step3_text, step_order=3, lead_name=lead_2602["name"]) == (False, "")

    # 2. Person name with NO website falls back cleanly to generic phrase (RU & EN)
    seq_ru_nosite = build_outreach_sequence(
        {"name": "Дмитрий Мирошников", "company": "Дмитрий Мирошников", "language": "ru"},
        copy_profile="softugc_v3_ru",
        language="ru",
        provider="telegram",
    )
    assert "для вашего проекта" in seq_ru_nosite.step2_text
    assert "для вашего проекта" in seq_ru_nosite.step3_text
    assert "Дмитрий" not in seq_ru_nosite.step2_text
    assert "Мирошников" not in seq_ru_nosite.step3_text

    seq_en_nosite = build_outreach_sequence(
        {"name": "John Smith", "company": "John Smith", "language": "en"},
        copy_profile="softugc_v3",
        language="en",
        provider="telegram",
    )
    assert "for your team" in seq_en_nosite.step2_text
    assert "for your funnel" in seq_en_nosite.step3_text
    assert "John Smith" not in seq_en_nosite.step2_text
    assert "John Smith" not in seq_en_nosite.step3_text

    # 3. Single-word human first names, mixed-script, parenthetical role, initials rejected; real brands preserved
    for bad_name in (
        "Дмитрий",
        "Sergey",
        "Дмитрий Мирошников",
        "Дмитрий (Дмитрий Мирошников)",
        "Дмитрий (Founder)",
        "Дмитрий Мирошников (Zoom)",
        "John (Founder)",
        "John Smith",
        "Ivan Петров",
        "Иван Petrov",
        "Дмитрий, CEO",
        "Дмитрий Мирошников / CEO",
        "Сидоров А.В.",
        "Dr. John Smith",
        "M. Ivanov",
        "Chloé Martin",
        "José García",
    ):
        assert is_person_name_not_brand(bad_name) is True, f"Expected person name: {bad_name!r}"
    for real_brand in (
        "Junheeth",
        "Svetik App",
        "Apergrex",
        "SlaydTop",
        "XPLabs",
        "Kurilo Cars",
        "Студия Ивана",
        "Клиника Дмитрия",
        "Золотое Яблоко",
        "ИП Мирошников",
        "ООО Иванов",
    ):
        assert is_person_name_not_brand(real_brand, lead_name=real_brand) is False, f"False positive: {real_brand!r}"
    assert "для вашего проекта" in build_v3_step2("ru", brand="Дмитрий")
    assert "for your funnel" in build_v3_step3("en", brand="Sergey")

    # 3b. Domain/host edge cases & no "your brand" leak in RU v3
    from leadgen.softugc_v3_copy import _brand_from_host
    from leadgen.outreach_copy import clean_brand_name, followup_one
    from leadgen.crm_mcp_push import build_lead_payload_from_dict

    assert _brand_from_host("app.foo.co.uk") == "Foo"
    assert _brand_from_host("blog.svetik-app.ru") == "Svetik App"
    assert _brand_from_host("lk.svetik-app.ru") == "Svetik App"
    assert _brand_from_host("jitsi.org") == ""
    assert _brand_from_host("stripe.com") == ""
    assert _brand_from_host("v2.0.ru") == ""
    assert clean_brand_name("Иван Петров", site="zoom.us", allow_cyrillic=True) == ""
    assert "Дмитрий Мирошников" not in followup_one("Дмитрий Мирошников", russian=True)
    assert "вашего проекта" in followup_one("Дмитрий Мирошников", russian=True)
    dict_payload = build_lead_payload_from_dict(
        {"name": "Дмитрий Мирошников", "username": "kissblessing", "bio": "test"},
        touch_mode="full",
    )
    assert dict_payload["company"] is None

    # 4. Violation detector catches RU, EN, mixed-script person names in Step 2/3, allows real brands & generic fallbacks
    assert has_v3_legacy_or_tag_violation("Поднимаю сообщение по органике для Дмитрий Мирошников. Сразу уточню.", step_order=2, lead_name="Дмитрий Мирошников")[0] is True
    assert has_v3_legacy_or_tag_violation("Последний короткий фоллоуап для Дмитрий Мирошников. Тест.", step_order=3, lead_name="Дмитрий Мирошников")[0] is True
    assert has_v3_legacy_or_tag_violation("Bumping this with quick proof for John Smith. No bots.", step_order=2, lead_name="John Smith")[0] is True
    assert has_v3_legacy_or_tag_violation("Closing the loop here for John Smith. Test tier.", step_order=3, lead_name="John Smith")[0] is True
    assert has_v3_legacy_or_tag_violation("Поднимаю сообщение по органике для Ivan Петров. Сразу уточню.", step_order=2, lead_name="Ivan Petrov")[0] is True
    assert has_v3_legacy_or_tag_violation("Поднимаю сообщение по органике для Дмитрий (Founder). Сразу уточню.", step_order=2, lead_name="Дмитрий")[0] is True
    assert has_v3_legacy_or_tag_violation("Поднимаю сообщение по органике для Svetik App. Сразу уточню.", step_order=2)[0] is False
    assert has_v3_legacy_or_tag_violation("Поднимаю сообщение по органике для вашего проекта. Сразу уточню.", step_order=2)[0] is False
    assert has_v3_legacy_or_tag_violation("Bumping this with quick proof for SlaydTop. No bots.", step_order=2)[0] is False
    assert has_v3_legacy_or_tag_violation("Bumping this with quick proof for your team. No bots.", step_order=2)[0] is False

    # 5. _render_step_text runtime self-heal (including username-only lead with lead_pool_usd -> no "your brand") + preview_outreach_batch Rule 5 gate
    dirty_rec = {
        "id": 2602,
        "name": "Дмитрий (Дмитрий Мирошников)",
        "company": "Дмитрий Мирошников",
        "note": "Заебал zoom? Попробуй svetik-app.ru ⚡⚡⚡",
        "step1_text": "Привет! Увидел Svetik App. Готовы протестировать органический трафик как дополнительный канал привлечения?",
        "step2_text": "Поднимаю сообщение по органике для Дмитрий Мирошников. Сразу уточню: это не боты.",
        "step3_text": "Последний короткий фоллоуап для Дмитрий Мирошников. Можно начать с разового теста: 500K за $1,500.",
    }
    meta_ru = {"segment": "b2b", "language": "ru", "copy_profile": "softugc_v3_ru", "provider": "telegram"}
    healed_s2 = _render_step_text({"template_text": "{followup_1}", "_campaign_meta": meta_ru}, 1, dirty_rec, campaign_name="SoftUGC — RU (TG)")
    healed_s3 = _render_step_text({"template_text": "{followup_2}", "_campaign_meta": meta_ru}, 2, dirty_rec, campaign_name="SoftUGC — RU (TG)")
    assert "для Svetik App" in healed_s2 and "Дмитрий Мирошников" not in healed_s2
    assert "для Svetik App" in healed_s3 and "Дмитрий Мирошников" not in healed_s3

    dirty_nosite = {**dirty_rec, "note": ""}
    healed_ns2 = _render_step_text({"template_text": "{followup_1}", "_campaign_meta": meta_ru}, 1, dirty_nosite, campaign_name="SoftUGC — RU (TG)")
    healed_ns3 = _render_step_text({"template_text": "{followup_2}", "_campaign_meta": meta_ru}, 2, dirty_nosite, campaign_name="SoftUGC — RU (TG)")
    assert "для вашего проекта" in healed_ns2 and "Дмитрий Мирошников" not in healed_ns2
    assert "для вашего проекта" in healed_ns3 and "Дмитрий Мирошников" not in healed_ns3

    uname_only_rec = {
        "id": 2603,
        "name": "",
        "company": "",
        "username": "somefounder",
        "lead_pool_usd": 5000,
        "step2_text": "",
    }
    healed_uo2 = _render_step_text({"template_text": "{followup_1}", "_campaign_meta": meta_ru}, 1, uname_only_rec, campaign_name="SoftUGC — RU (TG)")
    assert "your brand" not in healed_uo2.lower() and "для вашего проекта" in healed_uo2

    db_path = tmp_path / "v3_person_preview.db"
    conn = connect(db_path)
    init_db(conn)
    try:
        camp_ru = create_campaign(
            conn,
            name="SoftUGC — RU Test (TG)",
            daily_limit=20,
            segment="b2b",
            language="ru",
            copy_profile="softugc_v3_ru",
        )
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                campaign_id, telegram_user_id, username, name, company, note,
                step1_text, step2_text, step3_text,
                current_step, status, last_sent_at, created_at, updated_at
            ) VALUES (?, 6444006388, 'kissblessing', 'Дмитрий (Дмитрий Мирошников)', 'Дмитрий Мирошников',
                      'Заебал zoom? Попробуй svetik-app.ru ⚡⚡⚡',
                      'Привет! Увидел Svetik App. Готовы протестировать органический трафик как дополнительный канал привлечения?',
                      'Поднимаю сообщение по органике для Дмитрий Мирошников. Сразу уточню.',
                      'Последний короткий фоллоуап для Дмитрий Мирошников. Тест.',
                      1, 'in_progress', '2026-12-13T16:19:07', '2026-12-13T16:00:00', '2026-12-13T16:19:07'),
                     (?, 6444006389, 'pending_dirty_fu', 'Дмитрий Мирошников', 'Дмитрий Мирошников',
                      '',
                      'Привет, Дмитрий! Изучили ваш продукт. Готовы протестировать органический трафик как дополнительный канал привлечения?',
                      'Поднимаю сообщение по органике для Дмитрий Мирошников. Сразу уточню.',
                      'Последний короткий фоллоуап для Дмитрий Мирошников. Тест.',
                      0, 'pending', NULL, '2026-12-13T16:00:00', '2026-12-13T16:00:00')
            """,
            (int(camp_ru["id"]), int(camp_ru["id"])),
        )
        conn.commit()
        prev = preview_outreach_batch(conn, int(camp_ru["id"]), strict=False)
        assert any(
            v.get("code") == "legacy_v2_or_tag_leak_in_v3" and "Step 2" in str(v.get("message") or "")
            for v in prev["violations"]
        )
        assert any(
            v.get("code") == "legacy_v2_or_tag_leak_in_v3" and "Step 3" in str(v.get("message") or "")
            for v in prev["violations"]
        )
        # Also verify pending (step_idx == 0) dirty follow-ups are flagged!
        pending_rec_id = conn.execute(
            "SELECT id FROM campaign_recipients WHERE username = 'pending_dirty_fu'"
        ).fetchone()["id"]
        assert any(
            v.get("code") == "legacy_v2_or_tag_leak_in_v3"
            and v.get("recipient_id") == pending_rec_id
            and "Step 2" in str(v.get("message") or "")
            for v in prev["violations"]
        )
    finally:
        conn.close()


def test_v3_blocks_and_heals_parenthetical_bio_dumps_in_ru_and_en() -> None:
    from leadgen.softugc_v3_copy import (
        _sanitize_v3_brand,
        has_v3_legacy_or_tag_violation,
    )

    ru_cases = [
        (
            {
                "name": "",
                "company": "Nikis Way baby shop",
                "their_angle": "Ника Инст селлер ВБ Nikis Way baby shop",
            },
            "Привет! Посмотрели проект Nikis Way baby shop.",
            "Привет! Посмотрели Nikis Way baby shop (Ника Инст селлер ВБ Nikis Way baby shop). "
            "Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, "
            "гарантируем от 2M просмотров в месяц без съёмок и продакшена: вы платите за реальные просмотры, а не за ролики. "
            "Готовы протестировать это как дополнительный канал привлечения?",
        ),
        (
            {
                "name": "Артем",
                "company": "Trendino",
                "their_angle": "Основатель (авто монтаж и субтитры для рилсов)",
            },
            "Привет, Артем! Посмотрели проект Trendino.",
            "Привет, Артем! Посмотрели Trendino (Основатель (авто монтаж и субтитры для рилсов)). "
            "Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, "
            "гарантируем от 2M просмотров в месяц без съёмок и продакшена: вы платите за реальные просмотры, а не за ролики. "
            "Готовы протестировать это как дополнительный канал привлечения?",
        ),
        (
            {
                "name": "Эльвира",
                "company": "LEACOSMETIC",
                "their_angle": "Главный технолог и основатель бренда косметики LEACOSMETIC",
            },
            "Привет, Эльвира! Посмотрели проект LEACOSMETIC.",
            "Привет, Эльвира! Посмотрели LEACOSMETIC (Главный технолог и основатель бренда косметики LEACOSMETIC). "
            "Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, "
            "гарантируем от 2M просмотров в месяц без съёмок и продакшена: вы платите за реальные просмотры, а не за ролики. "
            "Готовы протестировать это как дополнительный канал привлечения?",
        ),
        (
            {
                "name": "Елена",
                "company": "NAILBRAND",
                "note": "Предприниматель. Магазины NAILBRAND и бренд Tint To Tin",
                "their_angle": "Предприниматель. Магазины NAILBRAND и бренд Tint To Tin",
            },
            "Привет, Елена! Посмотрели проект NAILBRAND.",
            "Привет, Елена! Посмотрели NAILBRAND (Предприниматель. Магазины NAILBRAND и бренд Tint To Tin). "
            "Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, "
            "гарантируем от 2M просмотров в месяц без съёмок и продакшена: вы платите за реальные просмотры, а не за ролики. "
            "Готовы протестировать это как дополнительный канал привлечения?",
        ),
    ]
    for lead_row, expected_prefix, bad_msg in ru_cases:
        clean_msg = build_v3_fallback_step1(lead_row, lang="ru")
        assert clean_msg.startswith(expected_prefix), f"Unexpected RU prefix: {clean_msg!r}"
        assert "(" not in clean_msg.split(".", 1)[0]
        assert validate_v3_step1(clean_msg, lang="ru", allow_tier1=False) == (True, "")
        assert has_v3_legacy_or_tag_violation(clean_msg, step_order=1) == (False, "")
        assert validate_v3_step1(bad_msg, lang="ru", allow_tier1=False)[0] is False
        assert has_v3_legacy_or_tag_violation(bad_msg, step_order=1)[0] is True

    en_lead = {"name": "", "company": "Esimplus", "their_angle": "For sure"}
    clean_en = build_v3_fallback_step1(en_lead, lang="en")
    assert clean_en.startswith("Hey, checked out what you're building at Esimplus.")
    assert "(" not in clean_en.split(".", 1)[0]
    assert validate_v3_step1(clean_en, lang="en") == (True, "")
    assert has_v3_legacy_or_tag_violation(clean_en, step_order=1) == (False, "")

    bad_en = (
        "Hey, looked at Esimplus (For sure). At SoftUGC we layer 2M+ guaranteed Tier-1 organic views/mo "
        "on top of your funnel across our owned TikTok, Reels and Shorts network without shoots or clippers: "
        "you pay for views, not videos. Would you be open to testing this as an extra acquisition layer?"
    )
    assert validate_v3_step1(bad_en, lang="en")[0] is False
    assert has_v3_legacy_or_tag_violation(bad_en, step_order=1)[0] is True

    dotted_bad = (
        "Привет, Игорь! Посмотрели Along.ae (бизнес в Дубае). Мы в SoftUGC запускаем органический трафик "
        "через собственную сетку TikTok, Reels и Shorts, гарантируем от 2M просмотров в месяц. "
        "Готовы протестировать это как дополнительный канал привлечения?"
    )
    assert validate_v3_step1(dotted_bad, lang="ru", allow_tier1=False)[0] is False
    assert has_v3_legacy_or_tag_violation(dotted_bad, step_order=1)[0] is True

    # Valid parenthetical in sentence 2 must still pass
    valid_s2_paren = (
        "Привет, Игорь! Посмотрели проект Along.ae. Мы в SoftUGC запускаем органический трафик "
        "через собственную сетку TikTok, Reels и Shorts (США/Европа), гарантируем от 2M Tier-1 просмотров в месяц. "
        "Готовы протестировать это как дополнительный канал привлечения?"
    )
    assert validate_v3_step1(valid_s2_paren, lang="ru", allow_tier1=True) == (True, "")
    assert has_v3_legacy_or_tag_violation(valid_s2_paren, step_order=1) == (False, "")

    # Brand sanitization strips parenthetical/pipe suffixes and rejects pure bio strings
    assert _sanitize_v3_brand("Trendino (Основатель (авто монтаж))") == "Trendino"
    assert _sanitize_v3_brand("NAILBRAND | Магазины косметики") == "NAILBRAND"
    assert _sanitize_v3_brand("Основатель зообренда Mello") == ""
    assert _sanitize_v3_brand("Делаю платья не для подиума, а для продаж") == ""
    assert _sanitize_v3_brand("Nikis Way baby shop") == "Nikis Way baby shop"
    assert _sanitize_v3_brand("Along.ae") == "Along.ae"
    assert _sanitize_v3_brand("Welmi.ai / Gymtone.ai") == "Welmi.ai / Gymtone.ai"

    # _render_step_text self-heals a dirty DB row with parenthetical bio dump
    ru_meta = {"segment": "b2b", "language": "ru", "copy_profile": "softugc_v3_ru", "provider": "telegram"}
    dirty_ru_rec = {
        "id": 3408,
        "name": "Елена",
        "company": "NAILBRAND",
        "step1_text": ru_cases[3][2],
    }
    healed_ru = _render_step_text(
        {"template_text": "{first_touch}", "_campaign_meta": ru_meta},
        0,
        dirty_ru_rec,
        campaign_name="Whales RU — TG",
    )
    assert healed_ru.startswith("Привет, Елена! Посмотрели проект NAILBRAND.")
    assert "Предприниматель" not in healed_ru
    assert "(" not in healed_ru.split(".", 1)[0]

