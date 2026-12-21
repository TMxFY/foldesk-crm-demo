from __future__ import annotations

from pathlib import Path
import re
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from leadgen import meta_ad_leads, outreach_copy, tg_llm_qualify

LEGACY_FORBIDDEN = "Creator" + "OS"


def test_meta_ad_leads_queries_and_tier1_en_defaults() -> None:
    queries = meta_ad_leads.SEARCH_QUERIES
    queries_set = set(queries)

    # Removed B2B & MMO noise queries
    for banned in (
        "B2B SaaS analytics",
        "ecommerce retention platform",
        "wealth building workshop",
        "AI sales assistant",
    ):
        assert banned not in queries_set, f"Stale noise query still present: {banned!r}"

    # All 10 new SoftUGC v6.10 US/EN queries present
    for expected in (
        "bible app",
        "habit blocker app",
        "screen time app",
        "menopause supplement",
        "pet insurance",
        "dog joint chews",
        "water filter TDS",
        "NCLEX prep",
        "real estate exam prep",
        "keepsake book",
    ):
        assert expected in queries_set, f"Missing v6.10 US/EN query: {expected!r}"

    # Default countries lead with Tier-1 EN and exclude GCC (opt-in only)
    assert meta_ad_leads.TARGET_COUNTRIES[:4] == ("US", "GB", "CA", "AU")
    assert not (set(meta_ad_leads.TARGET_COUNTRIES) & set(meta_ad_leads.GCC_COUNTRIES))
    assert set(meta_ad_leads.GCC_COUNTRIES) >= {"SA", "AE"}


def test_tg_llm_qualify_v610_pricing_golden_icp_and_hard_rejects() -> None:
    prompt = tg_llm_qualify.SYSTEM_PROMPT
    prompt_low = prompt.lower()

    assert LEGACY_FORBIDDEN.lower() not in prompt_low
    assert "SoftUGC" in prompt
    assert "revshare" not in prompt_low  # preserves legacy prompt hygiene assertion

    # v6.10 2-step offer & minimum buyer gate
    assert "$2,000" in prompt
    assert "2-mo Start" in prompt
    assert "500K" in prompt
    assert "2M+" in prompt
    assert "Scale Mo 3+" in prompt
    assert "6-10M/mo" in prompt
    assert "fixed + sales share" in prompt_low
    assert "LTV >= $125" in prompt
    assert "< $50" in prompt
    assert "$1,000/mo" in prompt

    # Golden ICP clusters before REJECT
    golden = prompt.split("REJECT", 1)[0].lower()
    for cluster_tok in (
        "bible",
        "painkiller",
        "staia",
        "glp-1-adjacent",
        "collagen",
        "menopause",
        "no injectable peptides",
        "pet insurance",
        "everhound",
        "$250-$3,000",
        "water filters/tds",
        "nclex",
        "mcat",
        "real estate",
        "whop content rewards",
    ):
        assert cluster_tok in golden, f"Missing Golden ICP token: {cluster_tok!r}"

    # Hard-rejects present in prompt (Hard Anti-ICP + REJECT)
    reject_tail = prompt.split("Hard Anti-ICP", 1)[1].lower()
    for rej_tok in (
        "токен / мемкоин",
        "memecoin",
        "token presales",
        "injectable peptides",
        "casino",
        "betting",
        "sweepstakes",
        "prediction-market prop gambling",
        "ofm",
        "b2b saas",
        "revenue-share only",
        "non-en geo-mismatched",
    ):
        assert rej_tok in reject_tail, f"Missing hard-reject rule: {rej_tok!r}"

    # Memecoin category removed from allowed CATEGORIES & prompt enum
    assert "Токен / мемкоин" not in tg_llm_qualify.CATEGORIES
    cat_line = next(ln for ln in prompt.splitlines() if ln.startswith("- category:"))
    assert "Токен / мемкоин" not in cat_line


@pytest.mark.parametrize(
    "builder_call",
    [
        lambda: outreach_copy.first_touch("BibleHabit", "Prayer habit app", category="SaaS / AI app"),
        lambda: outreach_copy.first_touch("BibleHabit", "Приложение для привычек", russian=True),
        lambda: outreach_copy.build_outreach_sequence(
            {"company": "Everhound", "category": "D2C", "their_angle": "Pet insurance for dogs"},
            copy_profile="b2b_legacy",
        ).step1_text,
        lambda: outreach_copy.build_outreach_sequence(
            {"company": "Everhound", "category": "D2C", "their_angle": "Страховка для питомцев"},
            copy_profile="whale_mass_ru",
        ).step1_text,
        lambda: outreach_copy.build_outreach_sequence(
            {"company": "Everhound", "category": "D2C", "their_angle": "Pet supplements"},
            copy_profile="whale_mass",
        ).step1_text,
        lambda: outreach_copy.build_outreach_sequence(
            {"company": "CreatorFlow", "category": "OFM"},
            copy_profile="ofm",
        ).step1_text,
        lambda: outreach_copy.build_outreach_sequence(
            {"company": "GulfApp", "business_type": "crypto_infobiz", "offer_model": "revshare_cpa", "gcc_tone": "growth"},
            copy_profile="gcc_mena_en",
        ).step1_text,
        lambda: outreach_copy.build_outreach_sequence(
            {"company": "GulfApp", "business_type": "ai_saas_app", "offer_model": "revshare_cpa", "gcc_tone": "brand"},
            copy_profile="gcc_mena_en",
        ).step1_text,
        lambda: outreach_copy.build_outreach_sequence(
            {"company": "خليج آب", "business_type": "crypto_infobiz", "offer_model": "revshare_cpa", "gcc_tone": "growth", "language_hint": "ar"},
            copy_profile="gcc_mena_ar",
        ).step1_text,
        lambda: outreach_copy.build_outreach_sequence(
            {"company": "خليج آب", "business_type": "ai_saas_app", "offer_model": "revshare_cpa", "gcc_tone": "brand", "language_hint": "ar"},
            copy_profile="gcc_mena_ar",
        ).step1_text,
        lambda: outreach_copy.upgrade_to_vlad_step1(
            f"Hey,\n\nSaw Acme. Paid ads are expensive.\n\n{outreach_copy.SOFTUGC_PITCH_TEXT}\n\n{outreach_copy.REVSHARE_OFFER_TEXT}",
            company="Acme",
            category="SaaS",
        ),
        lambda: outreach_copy.build_ofm_vlad_copy_batch(
            [{"company": "CreatorFlow", "their_angle": "IG traffic"}]
        )[0]["step1_text"],
    ],
)
def test_active_outreach_builders_never_pitch_revshare_only_or_step1_guarantee(builder_call) -> None:
    text = builder_call()
    low = text.lower()
    assert LEGACY_FORBIDDEN.lower() not in low
    assert "only cover the production costs" not in low
    assert "only cover production costs" not in low
    assert "себестоимость продакшна" not in low
    assert "تكلفة الإنتاج فقط" not in low
    assert outreach_copy.REVSHARE_OFFER_TEXT not in text
    assert not re.search(r"\b(?:rev[- ]?share|revenue[- ]?share|cpa)\b", low)
    # Cold Step 1 must not use guarantee/refund words
    assert not re.search(r"\b(?:guarantee|guaranteed|refund|refunds|money[- ]?back)\b", low)
    assert "гарант" not in low and "возврат" not in low and "рефанд" not in low
    assert "—" not in text and "–" not in text


def test_start_offer_text_aligns_with_v610() -> None:
    s = outreach_copy.START_OFFER_TEXT
    assert "$2,000" in s
    assert "2-month Start" in s
    assert "sales-share" in s
    assert "example reels" in s
    assert not re.search(r"\b(?:guarantee|guaranteed|refund|money[- ]?back|revshare|cpa)\b", s, re.I)
