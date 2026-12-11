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
from scripts import softugc_v3_prepare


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


def test_softugc_v3_prepare_canary_apply_db_consolidation_and_notes(tmp_path: Path) -> None:
    db_path = tmp_path / "crm_v3.db"
    cache_path = tmp_path / "cache.json"
    conn = connect(db_path)
    init_db(conn)
    try:
        cr_cols = {r[1] for r in conn.execute("PRAGMA table_info(campaign_recipients)").fetchall()}
        for col, ddl in (
            ("pain_angle", "TEXT"),
            ("quality_score", "REAL"),
            ("added_date", "TEXT"),
            ("variant_key", "TEXT"),
        ):
            if col not in cr_cols:
                conn.execute(f"ALTER TABLE campaign_recipients ADD COLUMN {col} {ddl}")
        lead_cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        if "do_not_contact" not in lead_cols:
            conn.execute("ALTER TABLE leads ADD COLUMN do_not_contact INTEGER DEFAULT 0")
        now = "2026-12-11T00:00:00"
        conn.execute(
            "INSERT INTO accounts (id, phone, session_path, telegram_username, status, health, provider, daily_limit, created_at, updated_at) "
            "VALUES (27, '+905340001122', 'data/sessions/tim_cros.session', 'tim_cros', 'connected', 'active', 'telegram', 20, ?, ?)",
            (now, now),
        )
        for cid, name, status, lang, prof in (
            (3, "TG Вакансии", "running", "en", "default"),
            (4, "Leadgen Auto (TG)", "running", "en", "default"),
            (22, "Whales EN — TG", "running", "en", "whale_mass"),
            (26, "Whales RU — TG", "draft", "ru", "whale_mass_ru"),
            (27, "SoftUGC — Реанимация EN (TG)", "paused", "en", "whale_mass"),
            (28, "SoftUGC — Реанимация RU (TG)", "paused", "ru", "whale_mass_ru"),
        ):
            conn.execute(
                "INSERT INTO campaigns (id, name, daily_limit, status, leadgen_enabled, language, segment, copy_profile, created_at, updated_at) "
                "VALUES (?, ?, 20, ?, 1, ?, 'b2b', ?, ?, ?)",
                (cid, name, status, lang, prof, now, now),
            )
            conn.execute(
                "INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, created_at) VALUES (?, 1, 0, '{first_touch}', ?)",
                (cid, now),
            )
        for lid, uname, name, comp, web in (
            (101, "en_lead_1", "Alex", "AlphaFit", "https://alphafit.io"),
            (102, "en_lead_2", "Sam", "BetaPay", "https://betapay.io"),
            (103, "ru_lead_1", "Иван", "ФинСервис", "https://finservice.ru"),
            (104, "ru_lead_2", "Олег", "СмартШоп", "https://smartshop.ru"),
        ):
            conn.execute(
                "INSERT INTO leads (id, username, name, company, url, provider, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'telegram', 'New', ?, ?)",
                (lid, uname, name, comp, web, now, now),
            )
        # Seed #27 with lead 101, #22 with duplicate 101 + unique 102, #26 with 103, #28 with 104
        for rid, cid, lid, uname, name, comp, web in (
            (1, 27, 101, "en_lead_1", "Alex", "AlphaFit", "https://alphafit.io"),
            (2, 22, 101, "en_lead_1", "Alex", "AlphaFit", "https://alphafit.io"),
            (3, 22, 102, "en_lead_2", "Sam", "BetaPay", "https://betapay.io"),
            (4, 26, 103, "ru_lead_1", "Иван", "ФинСервис", "https://finservice.ru"),
            (5, 28, 104, "ru_lead_2", "Олег", "СмартШоп", "https://smartshop.ru"),
        ):
            conn.execute(
                "INSERT INTO campaign_recipients (id, campaign_id, lead_id, username, name, company, website, current_step, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'pending', ?, ?)",
                (rid, cid, lid, uname, name, comp, web, now, now),
            )
        conn.execute(
            "INSERT INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_enabled', '0', ?)",
            (now,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('leadgen_config', ?, ?)",
            (
                json.dumps({
                    "b2b": {
                        "target_campaign_tg": "Leadgen Auto (TG)",
                        "sources": {"meta_ads": True, "google_maps": True, "yc_directory": True, "tg_channels": True},
                    }
                }),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    def fake_http(url: str) -> dict:
        return {
            "status_code": 200,
            "url": url,
            "html": "<html><body><h1>Fast product analytics</h1><script>fbq('init','123');</script></body></html>",
        }

    canary_res = softugc_v3_prepare.run_canary(
        db_path=db_path,
        limit=4,
        cache_path=cache_path,
        max_treg_usd=0.0,
        allow_treg=False,
        use_llm=False,
        http_fetch_fn=fake_http,
    )
    assert len(canary_res["cards"]) == 4
    en_canary = [c for c in canary_res["cards"] if c["language"] == "en"]
    ru_canary = [c for c in canary_res["cards"] if c["language"] == "ru"]
    assert en_canary and all(c["branch"] == "A" for c in en_canary)
    assert ru_canary and all(c["branch"] == "C" for c in ru_canary)
    assert all("meta pixel" not in c["step1_text"].lower() and "ретаргет" not in c["step1_text"].lower() for c in ru_canary)

    apply_res = softugc_v3_prepare.run_apply_db(
        db_path=db_path,
        cache_path=cache_path,
        max_treg_usd=0.0,
        allow_treg=False,
        use_llm=False,
        http_fetch_fn=fake_http,
    )
    assert apply_res["stats"]["migration"]["en_migrated"] == {"migrated": 1, "deduped": 1}
    assert apply_res["stats"]["migration"]["ru_migrated"] == {"migrated": 1, "deduped": 0}
    assert Path(apply_res["stats"]["backup_path"]).is_file()

    chk = connect(db_path)
    try:
        assert chk.execute("SELECT value FROM kv_settings WHERE key='outreach_autopilot_enabled'").fetchone()[0] == "0"
        lg = json.loads(chk.execute("SELECT value FROM kv_settings WHERE key='leadgen_config'").fetchone()[0])
        assert lg["b2b"]["target_campaign_tg"] == "SoftUGC — Реанимация EN (TG)"
        enabled_srcs = [k for k, v in lg["b2b"]["sources"].items() if v]
        assert set(enabled_srcs) == {"meta_ads", "tg_identity_bridge"}
        resolved_lg = get_leadgen_config(chk)
        default_keys = set(DEFAULT_LEADGEN_CONFIG["b2b"]["sources"].keys())
        assert default_keys.issubset(set(resolved_lg["b2b"]["sources"].keys()))
        assert {k for k, v in resolved_lg["b2b"]["sources"].items() if v} == {"meta_ads", "tg_identity_bridge"}
        assert chk.execute("SELECT COUNT(*) FROM campaign_recipients WHERE campaign_id=27 AND status='pending'").fetchone()[0] == 2
        assert chk.execute("SELECT COUNT(*) FROM campaign_recipients WHERE campaign_id=26 AND status='pending'").fetchone()[0] == 2
        assert chk.execute("SELECT COUNT(*) FROM notes WHERE source='manual' AND body LIKE '[SoftUGC v3 Dossier]%'").fetchone()[0] == 4
        for pid in (3, 4, 22, 28):
            assert chk.execute("SELECT status FROM campaigns WHERE id=?", (pid,)).fetchone()[0] == "paused"
    finally:
        chk.close()

    html_out = softugc_v3_prepare.render_review_html(apply_res)
    assert "SoftUGC v3" in html_out
    assert "AlphaFit" in html_out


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
