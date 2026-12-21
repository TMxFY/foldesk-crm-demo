#!/usr/bin/env python3
"""LLM-qualify enriched TG leads via Relay Fast (batched).

Replaces the dumb regex gating: for each lead the LLM looks at bio/name/username
and decides if this is a real buyer (founder/growth/marketing/BD with a product
that needs traffic), plus re-classifies category/role/project.

Input:  enriched JSONL (from tg_enrich_leads.py)
Output: qualified JSONL — only is_lead=true, with updated
        category/role/roles/project/project_url/what_they_do.

Env (.env in project root):
    LLM_BASE_URL            https://relay.fast/v1
    RELAYFAST_API_KEY       Relay Fast key (LLM_API_KEY is accepted too)
    LEADGEN_LLM_MODEL       primary model for lead-gen (default: claude-sonnet-5;
                            ladder: claude-haiku-5-5, grok, flash models; kimi-k3
                            is not used)
    LLM_CONCURRENCY         parallel first_touch calls (default: 12)
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import faulthandler
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any

import requests

try:
    faulthandler.enable()
except Exception:
    pass


def _ensure_safe_ssl_cert_env() -> None:
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return
    try:
        import certifi  # type: ignore

        ca_path = certifi.where()
        if ca_path and os.path.isfile(ca_path):
            os.environ["SSL_CERT_FILE"] = ca_path
            return
    except Exception:
        pass
    for cand in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem", "/etc/pki/tls/certs/ca-bundle.crt"):
        if os.path.isfile(cand):
            os.environ["SSL_CERT_FILE"] = cand
            return


_ensure_safe_ssl_cert_env()

# Legacy TypeSafe pre-classifier removed in Pareto cleanup; Relay Fast handles all qualification.
qualify_creator_rows = creator_filter = None
_ORIG_QUALIFY_CREATOR_ROWS = None

try:
    from relay_route import (
        chain,
        completions_url,
        endpoint as relay_endpoint,
        extract_gateway_error,
        is_billing_or_quota_error,
        is_kie_configured,
        note_failure,
        resolve_model,
    )
except ImportError:
    try:
        from leadgen.relay_route import (
            chain,
            completions_url,
            endpoint as relay_endpoint,
            extract_gateway_error,
            is_billing_or_quota_error,
            is_kie_configured,
            note_failure,
            resolve_model,
        )
    except ImportError:
        from scripts.relay_route import (
            chain,
            completions_url,
            endpoint as relay_endpoint,
            extract_gateway_error,
            is_billing_or_quota_error,
            is_kie_configured,
            note_failure,
            resolve_model,
        )

try:
    from supply_side import (
        NON_BUYER_ROLES,
        classify_whale_segment,
        has_insufficient_product_info,
        is_invalid_product_name,
        is_platform_or_social_url,
        is_rejected_buyer_category,
        is_truncated_or_bad_pitch,
        pick_best_product_url,
        sanitize_person_and_company,
        sniper_reject_reason,
        supply_reason,
        tag_whale_lead,
        whale_icp_reject_reason,
    )
except ImportError:
    try:
        from leadgen.supply_side import (
            NON_BUYER_ROLES,
            classify_whale_segment,
            has_insufficient_product_info,
            is_invalid_product_name,
            is_platform_or_social_url,
            is_rejected_buyer_category,
            is_truncated_or_bad_pitch,
            pick_best_product_url,
            sanitize_person_and_company,
            sniper_reject_reason,
            supply_reason,
            tag_whale_lead,
            whale_icp_reject_reason,
        )
    except ImportError:
        from scripts.supply_side import (
            NON_BUYER_ROLES,
            classify_whale_segment,
            has_insufficient_product_info,
            is_invalid_product_name,
            is_platform_or_social_url,
            is_rejected_buyer_category,
            is_truncated_or_bad_pitch,
            pick_best_product_url,
            sanitize_person_and_company,
            sniper_reject_reason,
            supply_reason,
            tag_whale_lead,
            whale_icp_reject_reason,
        )

try:
    from tg_scrape_posters import anti_icp_hard_drop_reason
except ImportError:
    try:
        from leadgen.tg_scrape_posters import anti_icp_hard_drop_reason
    except ImportError:
        try:
            from scripts.tg_scrape_posters import anti_icp_hard_drop_reason
        except ImportError:
            anti_icp_hard_drop_reason = None  # type: ignore[assignment]

try:
    from gemini_decision import (
        filter_b2c_leads_batch as _d2_filter_b2c_leads_batch,
        is_gemini_decision_configured as _is_d2_configured,
    )
except ImportError:
    try:
        from leadgen.gemini_decision import (
            filter_b2c_leads_batch as _d2_filter_b2c_leads_batch,
            is_gemini_decision_configured as _is_d2_configured,
        )
    except ImportError:
        _d2_filter_b2c_leads_batch = None  # type: ignore[assignment]
        _is_d2_configured = None  # type: ignore[assignment]

if os.environ.get("CRMTG_SKIP_DOTENV") != "1":
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
    except ImportError:
        # minimal .env parse fallback
        env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
        if os.path.exists(env_path):
            for line in open(env_path):
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

BASE_URL = (os.getenv("LLM_BASE_URL") or "https://relay.fast/v1").rstrip("/")
API_KEY = os.getenv("RELAYFAST_API_KEY") or os.getenv("LLM_API_KEY") or ""

BATCH_SIZE = 12
TIMEOUT = max(15, int(os.getenv("LLM_QUALIFY_TIMEOUT", "35") or "35"))
DEADLINE_SEC = max(60, int(os.getenv("LLM_QUALIFY_DEADLINE_SEC", "220") or "220"))

CATEGORIES = ["SaaS / AI app", "E-com / D2C", "CEX / биржа", "Проп трейдинг", "DeFi / DEX",
              "Медиа / контент", "Gaming / AI",
              "Платёжки / финтех", "Web3 (общее)", "Сервис / агентство"]
ROLES = ["Founder", "Marketing", "Community", "Creator/KOL", "Dev", "Trader", ""]
VALID_MONETIZATIONS = ("subscription", "ecom", "iap", "cpa_deposit", "paid_product", "none")
MIN_ICP_SCORE = 70

SYSTEM_PROMPT = """You qualify Strict B2C-Only consumer/prosumer product leads for SoftUGC (Sniper ICP Gate >= 70).

SoftUGC sells high-volume organic short-form video user acquisition (AI UGC + owned-network clipping, 183.5M views in 90 days, 1,500+ reels/mo mass production) to founders, CEOs, CMOs, and marketing/growth leads who own a MONETIZED product (real paid monetization + budget evidence) and short-form viral potential.

Golden ICP clusters (icp_score 70..100 when LTV $50-$100+ consumer/prosumer product + budget/scale evidence matches):
1. High-LTV Consumer / Prosumer SaaS & AI subscription apps (coaching, astrology, language learning, fitness, productivity, trading tools, video/creator tools) with paid subscriptions/trials and growth scale.
2. E-com / Shopify / TikTok Shop D2C brands (cosmetics/skincare, supplements/vitamins, health/wellness, consumer household/beauty/fitness brands) with paid ads or shop volume.
3. Crypto B2C wallets, portfolio trackers, exchanges, fintech cards, payment apps, and prop trading challenges / options & trading platforms with deposit/subscription/challenge monetization.
4. High-ticket info-products, coaching programs, and education businesses with paid cohorts/ads.
5. Large aesthetic, dental, dermatology, telehealth, lab-testing, and multi-location medical clinics / health-tech brands (especially in GCC/MENA — Saudi Arabia, UAE, Qatar, Kuwait) running paid ads or scaling patient acquisition.
6. Faith/Bible/Prayer & "Painkiller" consumer apps (habit-breaking, quit-porn/vaping/screen-time, breakup, ADHD, AI beauty — Staia lookalikes) with paid subscriptions/trials.
7. GLP-1-adjacent compliant wellness & 40-65+ supplements (collagen, protein, electrolytes, menopause — strictly NO injectable peptides) with subscription or repeat D2C monetization.
8. Pet insurance, vet telehealth & high-repeat pet supplements/tech (Everhound lookalikes) with strong recurring LTV.
9. High-ticket home wellness/biohacking hardware & keepsakes ($250-$3,000 AOV: water filters/TDS, red light, cold plunge, air purifier) with active paid acquisition.
10. High-stakes exam/licensing prep (NCLEX/MCAT/Real Estate) & funded Whop Content Rewards buyers with commercial campaign budgets.

Paid Scale Evidence rule (CRITICAL):
- Active paid video advertising (source in ["meta_ads", "tiktok_ads", "tiktok_shop", "whop_content_rewards", "d2c_whatsapp"]), proven store traction (source="app_stores" with rating_count >= 300), active hiring for UGC/Short-Form/Paid Social (source="ats_hiring"), or monetized YC/PH consumer/prosumer products (subscription, app IAP, paid product) ALREADY prove commercial budget and monetization. Do NOT lower icp_score below 70 solely because an ad snippet or short bio does not print explicit MRR or LTV dollar numbers.
- Real consumer/prosumer/fintech/trading/AI/D2C advertisers running video ads with monetized plans/apps and short_form_fit=true should score icp_score 70..95 with is_lead=true.

Pricing & Budget Floor (SoftUGC v6.10 2-step offer):
- 2-step offer: $2,000 upfront / 2-mo Start (500K contractual guarantee, 2M+ forecast) -> Scale Mo 3+ (6-10M/mo, fixed + sales share). Legacy monthly reference: $1,500 (~150,000 RUB/mo or 150k RUB/mo) starter floor, $2,000 (~200,000 RUB/mo or 200k RUB/mo) target tier.
- Minimum buyer gate: 6-mo LTV >= $125 (hard reject < $50), monthly marketing budget >= $1,000/mo.
- Reject (is_lead=false, icp_score < 70) any lead with stated budget explicitly below $1,000/mo, zero marketing budget, or 6-mo LTV < $50.

Hard Anti-ICP (MUST return is_lead=false, icp_score=0, monetization="none"):
1. Freebie freelancers & zero-budget hopefuls: Nigerian/freelance SMM or design profiles hoping for freebies, "looking for free", "work for free", "no budget", "zero budget", "на халяву", "бесплатно" without an own paid product/agency.
2. OF / OnlyFans / OFM virtual assistants (VAs), chatters, and OFM account managers (OFM share must stay 0%).
3. Indie / solo developers or creators looking for revenue-share only, CPA-only, or commission-only without a fixed upfront fee ("только за процент", "без фикса", "no fixed fee").
4. Memecoins, token presales, and "Токен / мемкоин" launches (0% fit).
5. Direct injectable peptides and prescription injectable GLP-1 sellers (only GLP-1-adjacent compliant wellness/supplements are eligible).
6. Casino, betting, sweepstakes, and prediction-market prop gambling operators.
7. Pure B2B SaaS, agencies, sub-$1K/mo buyers, and non-EN geo-mismatched leads when targeting the US phone fleet.

Profile Green Flags (positive context when evaluating Telegram profiles):
1. Real human first/last name (not a channel title, store spam, or ALL CAPS brand ad).
2. TG Premium active.
3. Bio not written in ALL CAPS.
4. Zero emojis in bio.
5. Avatar without lightning, fire, or cringe visual effects (visual calibration review).

Mature Buyer High-Priority Signals ("will buy", favor icp_score 80..95 when paired with monetized product):
1. Realist: already ran acquisition (ads, SEO, influencers, UGC) and knows organic needs time beyond month 1.
2. Has real marketing budget (>= $1,500/mo starter or $2,000/mo target; >= 150k-200k RUB/mo) and treats testing rationally ("the only guarantee is the number of attempts").
3. Thinks in outcome metrics (clicks, views, signups, users, purchases) rather than "price per 1 video".
4. Driven by numbers and unit economics, not FOMO or fear.

REJECT (is_lead=false, icp_score < 70, or monetization="none"):
- Gaming / Roblox / Fortnite / FiveM / UEFN, mobile & PC games, low-CPM gaming studios, game servers, hobby browser games, and 3D modeler / Roblox builder recruitment threads.
- Solopreneurs, indie hackers without revenue (no verified MRR/paying scale and no active paid video ads), hobby/weekend/side projects without budget (monetization="none"), micro-arbitrage, and cheap low-margin e-com (cheap dropshipping gadgets, low-AOV trinkets under $50 LTV).
- Agencies, PR firms (e.g. FINPR, Marketacross, ev.agency, apPRove), GTM/marketing/SEO/PR/SMM/dev consultancies, fractional CMOs, SEO specialists, web studios ("сайты под ключ"), talent-visa/relocation consultants, outsource studios, recruiters, B2B sales agencies, targetologists, B2B mentors/business schools/sales communities, storymakers ("Сервис / агентство").
- B2B SaaS, 1C/Bitrix24/amoCRM/CRM integration, enterprise software, B2B/merchant payments, acquiring ("эквайринг"), chargeback prevention (e.g. OutCharge), company registration/incorporation, B2B video hosting, B2B ad platforms, event ticketing SaaS, business appraisal, corporate merch ("корпоративный мерч"), VC warming, and offline local services (laundries, offline conferences).
- B2B AI automation & dev consulting: AI employees/agents for business ("ИИ-сотрудники", "ИИ-агенты для бизнеса", e.g. Evahelp.ai), team copilots, n8n/RAG/automation workshops, Highload/systems architecture consulting, WhatsApp Business API / social API connectors, API key resellers, Claude Code / agentic engineering dev tools.
- Competitors & outreach tools: AI content factories ("контент-завод", autoposting, viral reels trend trackers), mass TG outreach bots/services, TG ad slot sellers.
- iGaming / gambling / betting / casino / sweepstakes / prediction-market prop gambling operators and affiliate recruiters (NOT SoftUGC organic UGC buyers).
- Memecoins / token presales / "Токен / мемкоин" launches, direct injectable peptides / injectable GLP-1 sellers, OFM (0%), sub-$1K/mo or revenue-share only leads, and non-EN geo-mismatched leads when targeting the US phone fleet.
- Bot hosting / managed server hosting, pure B2D dev-only CLI/SDKs/APIs/infra with no consumer/prosumer short-form angle, open-source repos/tools without paid product monetization, ethical hacking/recovery APIs, coding quizzes.
- Forum job seekers, freelancers, pure traders/investors without a product, community mods.

Calibration Few-Shot Anchors (30-lead + prod campaign audit):
- STRONG YES archetypes (is_lead=true, icp_score 72..95): Consumer AI & mobile subscription apps (Calorie.ai, ArtWorkout, MOZG AI, Monetor, Momeditation, SlaydTop, HealthAILens, Personal Tarot), D2C/E-com consumer brands (Cure Hydration, Depology, Kopari Beauty, Maison Sarah Lavoine, Mattcooperbites), Consumer Crypto/TON/Wallets/DEX/Prop Trading (Walbi, Wirex, xRocket, storm.tg, IMBA Wallet, BFinance, RebelsFunding, Hola Prime Prop, Avantir EA), CEOs/ex-CEOs of major IT/E-com products (Orbo.ru, inSales.ru), and direct requests for high-converting consumer ad videos, VK clips, or app promotion.
- STRONG NO archetypes (reject: is_lead=false, icp_score < 70): B2B web/SEO/PR/GTM agencies & fractional CMOs, B2B acquiring/chargeback/company-registration fintech (OutCharge, SWIFT BLOCKCHAIN), B2B AI employees/n8n/1C/highload consulting (Evahelp.ai, n8n, publora.com), AI content-factories/mass TG outreach (apergrex.ru, @kontentzavodai), corporate merch, B2B mentors/business schools, iGaming affiliate/FTD traffic recruiters, visa/relocation consultants, iPhone/phone-farm rental infra (NodeTheory.io), free sponsor-funded indie pet projects, and solo courses without an own B2C product.

For EACH lead in the input array decide:
- is_lead: true ONLY if Founder/CEO/CMO/Marketing/Growth/Advertiser of an own monetized product with short-form viral potential and commercial budget/ads/store evidence — NEVER Gaming/Roblox/Fortnite/FiveM, agencies, consultancies, pure B2D dev-only CLI/SDK/infra, robotics/hardware makers, universities, or free hobbies
- Note on famous / minimal-bio founders: do NOT reject a well-known or verified B2C founder solely because their Telegram bio is short or empty if `name` + `username`, `personal_channel`, `sample`, or `founder_evidence` proves they run/own a consumer/prosumer B2C product (still NEVER fabricate a product without evidence).
- icp_score: integer 0..100 (70..95 for verified monetized products with Paid Scale Evidence or clear monetization + short_form_fit; < 70 for unmonetized, pure enterprise B2B ERP/devops without short-form consumer angle, agencies, or weak fit)
- monetization: one of ["subscription", "ecom", "iap", "cpa_deposit", "paid_product", "none"]
- short_form_fit: bool (true if product can convert from TikTok/Reels/Shorts)
- category: one of [SaaS / AI app, E-com / D2C, CEX / биржа, Проп трейдинг, DeFi / DEX, Медиа / контент, Платёжки / финтех, Web3 (общее), Сервис / агентство]
- role: one of [Founder, Marketing, Community, Creator/KOL, Dev, Trader, ""]
- project: clean product/brand name (strip "Show HN:", numbering, URLs, human names) or ""
- project_url: product website URL (not t.me/twitter/linkedin), else ""
- what_they_do: short description, max 90 chars, language of the bio

Respond with STRICT JSON only: an array of objects in the SAME ORDER as input:
[{"is_lead": bool, "icp_score": 0, "monetization": "subscription", "short_form_fit": bool, "category": "...", "role": "...", "project": "...", "project_url": "...", "what_they_do": "..."}, ...]
No markdown, no commentary, just the JSON array. The array length MUST equal the input length."""


def lead_view(i, r):
    return {
        "n": i,
        "name": r.get("name") or "",
        "username": r.get("username") or "",
        "source": r.get("source") or r.get("lead_source") or "",
        "group": r.get("group") or "",
        "role": r.get("role") or "",
        "bio": (r.get("bio") or "")[:400],
        "personal_channel": (r.get("personal_channel") or "")[:240],
        "sample": (r.get("sample") or "")[:240],
        "founder_evidence": (r.get("founder_evidence") or "")[:300],
        "project": r.get("project") or r.get("company") or "",
        "project_url": r.get("project_url") or "",
        "what_they_do": (r.get("what_they_do") or "")[:200],
        "cta_type": r.get("cta_type") or "",
        "pool_usd": r.get("pool_usd"),
        "rating_count": r.get("rating_count"),
        "country_code": r.get("country_code") or "",
        "has_monetization_signal": bool(r.get("has_monetization_signal")),
        "has_agency_signal": bool(r.get("has_agency_signal")),
        "links": [l for l in (r.get("links") or []) if isinstance(l, str)][:5],
        "profile_green_flags": [f for f in (r.get("profile_green_flags") or []) if isinstance(f, str)][:5],
        "profile_quality_score": r.get("profile_quality_score"),
        "premium": bool(r.get("premium")) if "premium" in r else None,
    }


def call_llm(batch, model, timeout=None):
    """Send one batch to active LLM gateway (Relay Fast by default); return parsed list or raise."""
    api_key, eff_base = relay_endpoint()
    if not api_key and not is_kie_configured():
        api_key = (API_KEY or "").strip()
        if not eff_base:
            eff_base = (BASE_URL or "https://relay.fast/v1").rstrip("/")
    req_model = resolve_model(model, eff_base) if is_kie_configured() else model
    if not api_key:
        raise RuntimeError("LLM API key (RELAYFAST_API_KEY / LLM_API_KEY) not configured")
    eff_timeout = TIMEOUT if timeout is None else max(3.0, float(timeout))
    payload = {
        "model": req_model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(
                [lead_view(i, r) for i, r in enumerate(batch)], ensure_ascii=False)},
        ],
        "temperature": 0,
    }
    resp = requests.post(
        completions_url(req_model, eff_base),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SoftUGC-Leadgen/1.0",
        },
        json=payload,
        timeout=(min(5.0, eff_timeout), eff_timeout),
    )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError(f"non-dict response: {str(data)[:200]}")
    gw_err = extract_gateway_error(data)
    if gw_err is not None:
        err_code, err_msg = gw_err
        syn_resp = requests.Response()
        syn_resp.status_code = err_code
        syn_resp._content = json.dumps(data, ensure_ascii=False).encode("utf-8")
        raise requests.HTTPError(f"{err_code}: {err_msg[:200]}", response=syn_resp)
    choices = data.get("choices") or []
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError(f"missing choices in response: {str(data)[:200]}")
    msg = choices[0].get("message")
    raw_content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(raw_content, str) or not raw_content.strip():
        raise ValueError(f"empty LLM content: {raw_content!r}")
    content = raw_content.strip()
    # strip markdown fences if the model wraps anyway
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.MULTILINE).strip()
    # find the JSON array even if there's stray text
    m = re.search(r"\[.*\]", content, flags=re.DOTALL)
    if not m:
        raise ValueError(f"no JSON array in response: {content[:200]}")
    return json.loads(m.group(0))


def call_llm_retry(batch, *, deadline_mono: float | None = None):
    last = None
    models = chain()
    supports_timeout = "timeout" in inspect.signature(call_llm).parameters
    per_model_cap = min(float(TIMEOUT), 35.0) if len(models) > 1 else float(TIMEOUT)
    for index, model in enumerate(models):
        clamped_by_deadline = False
        if deadline_mono is not None:
            rem = deadline_mono - time.monotonic()
            if rem <= 1.0:
                raise TimeoutError("qualify_wall_clock_deadline")
        try:
            if index:
                print(f"    using model {model}", file=sys.stderr)
            if deadline_mono is not None and supports_timeout:
                rem_budget = max(3.0, deadline_mono - time.monotonic() - 0.5)
                req_timeout = min(per_model_cap, rem_budget)
                clamped_by_deadline = req_timeout < per_model_cap - 0.5
                return call_llm(batch, model, timeout=req_timeout)
            if supports_timeout:
                return call_llm(batch, model, timeout=per_model_cap)
            return call_llm(batch, model)
        except requests.HTTPError as exc:
            last = exc
            response = exc.response
            status = response.status_code if response is not None else 0
            body = (response.text or "")[:400] if response is not None else ""
            if is_billing_or_quota_error(status, body):
                print(
                    f"ERROR: LLM billing/quota exhausted ({status}): {body[:180]}",
                    file=sys.stderr,
                )
                raise
            if note_failure(model, status, body):
                print(f"    {model} unavailable ({status}), next model", file=sys.stderr)
                continue
            raise
        except (requests.RequestException, TimeoutError, ValueError, KeyError, IndexError) as exc:
            last = exc
            if isinstance(exc, (requests.Timeout, TimeoutError, FuturesTimeoutError)):
                if clamped_by_deadline:
                    raise TimeoutError("qualify_wall_clock_deadline") from exc
                # Immediately retire a timed-out model for this process so remaining batches jump to fast fallbacks.
                note_failure(model, 408, "timeout")
                note_failure(model, 408, "timeout")
                print(f"    {model} timed out ({exc.__class__.__name__}), retiring for this run", file=sys.stderr)
                continue
            if note_failure(model, 0, ""):
                print(f"    {model} failed ({exc.__class__.__name__}), next model", file=sys.stderr)
                continue
            raise
    if last is not None:
        raise last
    raise RuntimeError("no LLM models available in chain")


def _default_monetization_for_category(cat: str, is_lead: bool) -> str:
    if not is_lead:
        return "none"
    if cat == "SaaS / AI app":
        return "subscription"
    if cat == "E-com / D2C":
        return "ecom"
    if cat == "Gaming / AI":
        return "iap"
    if cat in {"Проп трейдинг", "CEX / биржа", "DeFi / DEX", "Платёжки / финтех"}:
        return "cpa_deposit"
    return "paid_product"


_ECOM_CATEGORY_ALIASES = frozenset({"e-com", "ecom", "ecommerce", "e-commerce", "d2c", "dtc", "shopify", "e-com / d2c", "shopify / d2c"})


def norm_result(res):
    """Coerce one LLM result into a safe dict; None if unusable."""
    if not isinstance(res, dict):
        return None
    is_lead = bool(res.get("is_lead"))
    raw_cat = str(res.get("category") or "").strip()
    raw_mon = res.get("monetization")
    mon_norm_preview = str(raw_mon or "").strip().lower()
    if raw_cat.lower() in _ECOM_CATEGORY_ALIASES or (mon_norm_preview == "ecom" and raw_cat in ("", "Web3 (общее)", "Медиа / контент")):
        cat = "E-com / D2C"
    elif raw_cat in CATEGORIES:
        cat = raw_cat
    else:
        cat = "Web3 (общее)"
    role = res.get("role") if res.get("role") in ROLES else ""
    what = str(res.get("what_they_do") or "")[:90]
    url = str(res.get("project_url") or "")
    if url and not url.startswith(("http://", "https://")):
        url = ""

    if "icp_score" not in res or res.get("icp_score") is None:
        icp_score = 85 if is_lead else 0
    else:
        try:
            icp_score = max(0, min(100, int(round(float(res["icp_score"])))))
        except (TypeError, ValueError):
            icp_score = 0

    raw_mon = res.get("monetization")
    if raw_mon is None or str(raw_mon).strip() == "":
        monetization = _default_monetization_for_category(cat, is_lead)
    else:
        mon_norm = str(raw_mon).strip().lower()
        monetization = mon_norm if mon_norm in VALID_MONETIZATIONS else "none"

    if "short_form_fit" not in res or res.get("short_form_fit") is None:
        short_form_fit = bool(is_lead)
    else:
        short_form_fit = bool(res.get("short_form_fit"))

    return {
        "is_lead": is_lead,
        "icp_score": icp_score,
        "monetization": monetization,
        "short_form_fit": short_form_fit,
        "category": cat,
        "role": role,
        "project": str(res.get("project") or "")[:80],
        "project_url": url,
        "what_they_do": what,
    }


_VOLUNTEER_OR_FOR_HIRE_RE = re.compile(
    r"\[for\s*hire\]|\bfor\s+hire\b|\[volunteer|\bvolunteers?\b|\bunpaid\b",
    re.I,
)


def lead_text(row):
    parts = []
    for key in (
        "name",
        "username",
        "bio",
        "description",
        "who_is_summary",
        "personal_channel",
        "personal_channel_text",
        "niche",
        "lead_niche",
        "sample",
        "text",
        "what_they_do",
        "their_angle",
        "project",
        "company",
    ):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    return "\n".join(parts)


def annotate_whale_segment(row: dict[str, Any], *, min_icp_score: int = MIN_ICP_SCORE) -> dict[str, Any]:
    """Tag a qualified Whale ICP lead with segment='whale' without overwriting non-whale segments."""
    return tag_whale_lead(row, min_icp_score=min_icp_score, require_qualified=False)


def _anti_icp_reason_for_row(row: dict[str, Any]) -> str:
    if anti_icp_hard_drop_reason is None or not isinstance(row, dict):
        return ""
    profile_text = "\n".join(
        str(row.get(k) or "").strip()
        for k in (
            "name",
            "username",
            "bio",
            "description",
            "who_is_summary",
            "personal_channel",
            "personal_channel_text",
            "what_they_do",
            "their_angle",
            "project",
            "company",
        )
        if isinstance(row.get(k), str) and str(row.get(k)).strip()
    )
    sample_text = "\n".join(
        str(row.get(k) or "").strip()
        for k in ("sample", "text")
        if isinstance(row.get(k), str) and str(row.get(k)).strip()
    )
    commercial_parts = [p for p in (profile_text, sample_text) if p]
    for url_key in ("project_url", "website", "site", "url"):
        val = str(row.get(url_key) or "").strip()
        if val:
            commercial_parts.append(val)
    if row.get("has_monetization_signal"):
        commercial_parts.append("paid_product")
    return anti_icp_hard_drop_reason(
        profile_text,
        sample_text,
        commercial_text="\n".join(commercial_parts),
    )


def _product_reality_reject_reason(row: dict) -> str:
    anti_icp_err = _anti_icp_reason_for_row(row)
    if anti_icp_err:
        return anti_icp_err
    cat = str(row.get("category") or "").strip()
    if is_rejected_buyer_category(cat):
        return f"rejected_category:{cat}"
    whale_err = whale_icp_reject_reason(row, category=cat or None)
    if whale_err:
        return whale_err
    role = str(row.get("role") or "").strip()
    if role and role in NON_BUYER_ROLES:
        return f"non_buyer_role:{role}"
    proj = str(row.get("project") or row.get("company") or "").strip()
    if is_invalid_product_name(proj):
        return f"invalid_product:{proj!r}"
    for angle_key in ("what_they_do", "their_angle", "our_angle"):
        if has_insufficient_product_info(row.get(angle_key)):
            return f"insufficient_product_info:{angle_key}"
    raw_pitch = row.get("first_touch") if row.get("first_touch") is not None else row.get("step1_text")
    if raw_pitch is not None and str(raw_pitch).strip() != "" and is_truncated_or_bad_pitch(str(raw_pitch)):
        return "truncated_or_bad_pitch"
    return ""


def gate_before_model(rows):
    """Drop supply-side, volunteer/[FOR HIRE], anti-ICP, and known agency/dev-OSS rows across ALL sources."""
    kept, notes = [], []
    for row in rows or []:
        blob = lead_text(row)
        reason = _anti_icp_reason_for_row(row) or sniper_reject_reason(row) or supply_reason(blob)
        if not reason:
            vm = _VOLUNTEER_OR_FOR_HIRE_RE.search(blob)
            if vm:
                reason = vm.group(0)
        if not reason and is_rejected_buyer_category(row.get("category")):
            reason = f"category={row.get('category')}"
        if not reason and has_insufficient_product_info(blob):
            reason = "insufficient_product_info"
        raw_pitch = row.get("first_touch") if row.get("first_touch") is not None else row.get("step1_text")
        if not reason and raw_pitch is not None and str(raw_pitch).strip() != "" and is_truncated_or_bad_pitch(str(raw_pitch)):
            reason = "truncated_pitch"
        if reason:
            notes.append((row, reason))
            continue
        kept.append(row)
    return kept, notes


def _quarantine_row(row: dict, reason: str, quarantine_list: list[dict]) -> None:
    q = dict(row)
    q["qualified"] = False
    q["quarantine_reason"] = reason
    quarantine_list.append(q)


def _run_typesafe_safely(rows: list[dict]) -> list[dict | None]:
    """Run TypeSafe pre-classification isolated from SIGSEGV/TLS crashes.

    When using the real TypeSafe SDK, execute in a bounded child process so any
    native C-extension segfault (e.g., rc=-11) degrades gracefully to ``None``
    per row (letting Relay Fast evaluate every row) instead of killing the stage.
    """
    if not rows or not qualify_creator_rows or os.getenv("TYPESAFE_ENABLED", "1").lower() in {"0", "false", "no"}:
        return []
    use_subprocess = (
        qualify_creator_rows is _ORIG_QUALIFY_CREATOR_ROWS
        and os.getenv("TYPESAFE_IN_SUBPROCESS", "1").lower() not in {"0", "false", "no"}
    )
    if use_subprocess:
        _ensure_safe_ssl_cert_env()
        worker_env = dict(os.environ)
        worker_env.setdefault("TYPESAFE_CONCURRENCY", "4")
        worker_timeout = max(15, int(os.getenv("TYPESAFE_WORKER_TIMEOUT", "90") or "90"))
        try:
            proc = subprocess.run(
                [sys.executable, os.path.abspath(__file__), "--typesafe-worker"],
                input=json.dumps(rows, ensure_ascii=False),
                capture_output=True,
                text=True,
                timeout=worker_timeout,
                env=worker_env,
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, list) and len(parsed) == len(rows):
                    return [x if isinstance(x, dict) else None for x in parsed]
            print(
                f"TypeSafe worker unavailable (rc={proc.returncode}); using Relay Fast for all rows",
                file=sys.stderr,
            )
            return [None] * len(rows)
        except Exception as exc:
            print(f"TypeSafe worker error; using Relay Fast for all rows ({exc})", file=sys.stderr)
            return [None] * len(rows)
    try:
        import asyncio
        res = asyncio.run(qualify_creator_rows(rows))
        if isinstance(res, list) and len(res) == len(rows):
            return res
        return [None] * len(rows)
    except Exception as exc:
        print(f"TypeSafe unavailable; using Relay Fast for all rows ({exc})", file=sys.stderr)
        return [None] * len(rows)


_TYPESAFE_RESCUE_SOURCES = frozenset(
    {
        "tg_channel_graph",
        "tg_groups",
        "tg_ad_spy",
        "tma_apps",
        "yc",
        "meta_ads",
        "app_stores",
        "high_yield_veins",
        "whop_content_rewards",
        "tiktok_ads",
        "tiktok_shop",
    }
)


def _row_has_real_product_url(row: dict[str, Any]) -> bool:
    source = str(row.get("source") or row.get("lead_source") or "").strip().lower()
    if source not in _TYPESAFE_RESCUE_SOURCES:
        return False
    best_url = pick_best_product_url(row)
    return bool(best_url and not is_platform_or_social_url(best_url))


def _call_creator_filter(ts: dict[str, Any] | None, *, has_product_url: bool) -> str:
    if not creator_filter:
        return "uncertain"
    try:
        params = inspect.signature(creator_filter).parameters
    except (TypeError, ValueError):
        params = {}
    if "has_product_url" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return creator_filter(ts, has_product_url=has_product_url)
    return creator_filter(ts)


def qualify_loaded(
    rows,
    *,
    batch_size,
    quarantine_out: list[dict] | None = None,
    quarantine_dir: str | None = None,
):
    original = [dict(r) for r in (rows or []) if isinstance(r, dict)]
    input_total = len(original)
    quarantine: list[dict] = quarantine_out if quarantine_out is not None else []

    kept, notes = gate_before_model(original)
    dropped = 0
    for row, reason in notes:
        dropped += 1
        _quarantine_row(row, f"pre_gate:{reason}", quarantine)
        print(f"    - supply/pre-gate: {row.get('name')} (@{row.get('username') or '-'}) {reason}",
              file=sys.stderr)
    rows = kept
    route_models = chain()  # Warm catalog once on main thread (capped at 15s) before stage deadline.
    stage_started = time.monotonic()
    stage_deadline = stage_started + DEADLINE_SEC

    print(f"Qualifying {input_total} leads in batches of {batch_size} "
          f"(route {' → '.join(route_models)})", file=sys.stderr)

    out = []
    fast_path = os.getenv("TYPESAFE_FAST_PATH", "0").lower() in {"1", "true", "yes"}
    ts_results = _run_typesafe_safely(rows)
    if ts_results:
        print(f"TypeSafe judgments: {sum(x is not None for x in ts_results)}/{len(rows)}", file=sys.stderr)

    routed = []
    for row, ts in zip(rows, ts_results or [None] * len(rows)):
        has_product_url = _row_has_real_product_url(row)
        route = _call_creator_filter(ts, has_product_url=has_product_url)
        ts_fit = float(ts.get("typesafe_fit") or 0.0) if isinstance(ts, dict) else 0.0
        ts_cat = (
            str(ts.get("typesafe_category") or row.get("category") or "")
            if isinstance(ts, dict)
            else str(row.get("category") or "")
        )
        if (
            route == "drop"
            and has_product_url
            and isinstance(ts, dict)
            and not is_rejected_buyer_category(ts_cat)
            and ts_fit > 0.15
        ):
            route = "uncertain"
        if route == "drop":
            dropped += 1
            _quarantine_row(row, "typesafe_drop", quarantine)
            continue
        row = dict(row)
        if (
            ts
            and route == "keep"
            and fast_path
            and ts_fit >= 0.80
            and row.get("has_monetization_signal")
            and not row.get("has_agency_signal")
            and not sniper_reject_reason(row)
        ):
            ts_cat = str(ts.get("typesafe_category") or row.get("category") or "")
            ts_role = str(ts.get("typesafe_role") or row.get("role") or "")
            if is_rejected_buyer_category(ts_cat) or (ts_role and ts_role in NON_BUYER_ROLES):
                dropped += 1
                _quarantine_row(row, f"fast_path_reject:{ts_cat}:{ts_role}", quarantine)
                continue
            row["typesafe_qualified"] = True
            row["qualified"] = True
            row["typesafe_fit"] = round(ts_fit, 4)
            row["icp_score"] = max(MIN_ICP_SCORE, min(100, int(round(ts_fit * 100))))
            row.setdefault("monetization", _default_monetization_for_category(ts_cat, True))
            row.setdefault("short_form_fit", True)
            if ts_cat:
                row["category"] = ts_cat
            if ts_role and ts_role != "Other":
                row["role"] = ts_role
                row["roles"] = [ts_role]
            bad_reason = _product_reality_reject_reason(row)
            if bad_reason:
                routed.append(row)
                continue
            out.append(annotate_whale_segment(row))
            continue
        routed.append(row)

    rows = routed
    if (
        rows
        and _is_d2_configured is not None
        and _d2_filter_b2c_leads_batch is not None
        and _is_d2_configured()
        and os.getenv("GEMINI_DECISION_PREFILTER", "1") != "0"
    ):
        d2_kept, d2_dropped, d2_stats = _d2_filter_b2c_leads_batch(rows, mode="sieve")
        for r_drop in d2_dropped:
            dropped += 1
            _quarantine_row(
                r_drop,
                f"gemini_decision2_sieve:b2c={r_drop.get('decision2_b2c_prob')}:anti={r_drop.get('decision2_anti_icp_prob')}",
                quarantine,
            )
        rows = d2_kept
        print(
            f"Gemini Decision 2 sieve: kept {d2_stats['kept']}/{d2_stats['evaluated']}, "
            f"dropped {d2_stats['dropped']}, degraded {d2_stats['degraded']}, "
            f"input_tokens={d2_stats['input_tokens']} -> Claude runs ONLY on survivors",
            file=sys.stderr,
        )

    total = len(rows)
    api_key = (relay_endpoint()[0] or API_KEY or "").strip()
    if total and not api_key:
        print("ERROR: LLM API key (RELAYFAST_API_KEY / LLM_API_KEY) not set; fail-closed quarantining uncertain rows", file=sys.stderr)
        for r in rows:
            dropped += 1
            _quarantine_row(r, "missing_llm_api_key", quarantine)
        rows = []
        total = 0

    print(f"TypeSafe primary: {len(out)} KEEP, {dropped} DROP; Relay Fast recheck {total} UNCERTAIN"
          + (" (fast-path enabled)" if fast_path else " (sniper LLM gate)"), file=sys.stderr)
    batch_slices = [rows[start:start + batch_size] for start in range(0, total, batch_size)]
    nbatches = len(batch_slices)
    batch_outcomes: list[tuple[str, Any]] = []
    retry_supports_deadline = "deadline_mono" in inspect.signature(call_llm_retry).parameters

    def _invoke_retry(b):
        if retry_supports_deadline:
            return call_llm_retry(b, deadline_mono=stage_deadline)
        return call_llm_retry(b)

    if nbatches >= 1:
        sem = threading.Semaphore(min(6, nbatches))
        slots: list[tuple[str, Any] | None] = [None] * nbatches
        done_events = [threading.Event() for _ in range(nbatches)]

        def _daemon_worker(idx: int, batch_slice: list[dict]) -> None:
            acquired = False
            try:
                rem_acquire = stage_deadline - time.monotonic()
                if rem_acquire <= 0.0:
                    slots[idx] = ("err", TimeoutError("qualify_wall_clock_deadline"))
                    return
                acquired = sem.acquire(timeout=rem_acquire)
                if not acquired or time.monotonic() >= stage_deadline:
                    slots[idx] = ("err", TimeoutError("qualify_wall_clock_deadline"))
                    return
                slots[idx] = ("ok", _invoke_retry(batch_slice))
            except Exception as exc:
                slots[idx] = ("err", exc)
            finally:
                if acquired:
                    sem.release()
                done_events[idx].set()

        threads: list[threading.Thread] = []
        for idx, b in enumerate(batch_slices):
            t = threading.Thread(target=_daemon_worker, args=(idx, b), daemon=True)
            t.start()
            threads.append(t)

        for idx, ev in enumerate(done_events):
            rem = max(0.0, stage_deadline - time.monotonic())
            if (ev.is_set() or ev.wait(timeout=rem)) and slots[idx] is not None:
                batch_outcomes.append(slots[idx])  # type: ignore[arg-type]
            else:
                batch_outcomes.append(("err", TimeoutError("qualify_wall_clock_deadline")))

    failed_batches_rows: list[dict] = []
    for bno, (batch, (status_tag, outcome)) in enumerate(zip(batch_slices, batch_outcomes), start=1):
        if status_tag == "err":
            e = outcome
            print(f"  batch {bno}/{nbatches} FAILED ({e}); fail-closed quarantining batch",
                  file=sys.stderr)
            for r in batch:
                dropped += 1
                failed_batches_rows.append(dict(r))
                _quarantine_row(r, f"llm_batch_error:{e.__class__.__name__}", quarantine)
            continue
        results = outcome

        if not isinstance(results, list) or len(results) != len(batch):
            got_len = len(results) if isinstance(results, list) else -1
            print(f"  batch {bno}: length mismatch {got_len} != {len(batch)}; fail-closed quarantining batch",
                  file=sys.stderr)
            for r in batch:
                dropped += 1
                failed_batches_rows.append(dict(r))
                _quarantine_row(r, "llm_length_mismatch", quarantine)
            continue

        for r, res in zip(batch, results):
            nr = norm_result(res) if res else None
            if nr is None:
                dropped += 1
                _quarantine_row(r, "unparseable_llm_item", quarantine)
                continue
            r2 = dict(r)
            merged_url = nr["project_url"] or r.get("project_url") or ""
            merged_what = nr["what_they_do"] or r.get("what_they_do") or ""
            raw_proj = nr["project"] or r.get("project") or r.get("company") or ""
            clean_name, clean_proj = sanitize_person_and_company(
                r.get("name"),
                raw_proj,
                site=merged_url,
                bio=r.get("bio") or merged_what,
            )
            r2.update({
                "name": clean_name if r.get("name") is not None else clean_name,
                "category": nr["category"],
                "role": nr["role"] or r.get("role") or "",
                "roles": [nr["role"]] if nr["role"] else (r.get("roles") or []),
                "project": clean_proj,
                "project_url": merged_url,
                "what_they_do": merged_what,
                "icp_score": nr["icp_score"],
                "monetization": nr["monetization"],
                "short_form_fit": nr["short_form_fit"],
            })
            if "company" in r2:
                r2["company"] = clean_proj

            if not nr["is_lead"] or is_rejected_buyer_category(nr["category"]):
                dropped += 1
                _quarantine_row(r2, "not_buyer_or_agency", quarantine)
                print(f"    - drop: {r.get('name')} (@{r.get('username') or '-'})",
                      file=sys.stderr)
                continue

            sniper_err = sniper_reject_reason(r2)
            if sniper_err:
                dropped += 1
                _quarantine_row(r2, f"sniper_reject:{sniper_err}", quarantine)
                continue

            has_explicit_own_product = (
                bool(r2.get("has_monetization_signal"))
                and nr["monetization"] in {"subscription", "ecom", "iap", "cpa_deposit"}
                and not is_invalid_product_name(clean_proj)
            )
            if r2.get("has_agency_signal") and not has_explicit_own_product:
                dropped += 1
                _quarantine_row(r2, "agency_site_signal", quarantine)
                continue

            if nr["monetization"] == "none":
                dropped += 1
                _quarantine_row(r2, "no_monetization", quarantine)
                continue

            if int(nr["icp_score"]) < MIN_ICP_SCORE:
                dropped += 1
                _quarantine_row(r2, f"low_icp_score:{nr['icp_score']}", quarantine)
                continue

            bad_reason = _product_reality_reject_reason(r2)
            if bad_reason:
                dropped += 1
                _quarantine_row(r2, bad_reason, quarantine)
                continue

            r2["llm_qualified"] = True
            r2["qualified"] = True
            out.append(annotate_whale_segment(r2))
        print(f"  batch {bno}/{nbatches}: kept {len(out)} so far, dropped {dropped}",
              file=sys.stderr)

    target_q_dir = (os.getenv("LEADGEN_STATE_DIR", "").strip() or (quarantine_dir or "").strip())
    if target_q_dir:
        failed_path = os.path.join(target_q_dir, "llm_failed_batches.jsonl")
        try:
            if failed_batches_rows and api_key:
                os.makedirs(target_q_dir, exist_ok=True)
                with open(failed_path, "w", encoding="utf-8") as fbh:
                    for frow in failed_batches_rows:
                        fbh.write(json.dumps(frow, ensure_ascii=False) + "\n")
            elif os.path.exists(failed_path):
                os.unlink(failed_path)
        except OSError as exc:
            print(f"# warning: could not update llm_failed_batches file: {exc}", file=sys.stderr)
    if quarantine and target_q_dir:
        try:
            os.makedirs(target_q_dir, exist_ok=True)
            q_path = os.path.join(target_q_dir, "quarantined_unqualified.jsonl")
            with open(q_path, "a", encoding="utf-8") as qfh:
                for qrow in quarantine:
                    qfh.write(json.dumps(qrow, ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"# warning: could not write quarantine file: {exc}", file=sys.stderr)

    print(f"Qualified {len(out)}/{input_total} leads (dropped {dropped})", file=sys.stderr)
    return out, dropped


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input")
    p.add_argument("--output")
    p.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    p.add_argument("--limit", type=int, default=0, help="debug limit")
    p.add_argument("--typesafe-worker", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args()

    if args.typesafe_worker:
        import asyncio
        raw_text = sys.stdin.read()
        rows_in = json.loads(raw_text) if raw_text.strip() else []
        if not isinstance(rows_in, list) or not qualify_creator_rows:
            print(json.dumps([None] * (len(rows_in) if isinstance(rows_in, list) else 0)))
            return
        res = asyncio.run(qualify_creator_rows(rows_in))
        print(json.dumps(res, ensure_ascii=False))
        return

    if not args.input or not args.output:
        p.error("--input and --output are required unless --typesafe-worker is set")

    rows = [json.loads(l) for l in open(args.input) if l.strip()]
    if args.limit:
        rows = rows[:args.limit]
    q_dir = os.getenv("LEADGEN_STATE_DIR", "").strip() or os.path.dirname(os.path.abspath(args.output))
    out, _dropped = qualify_loaded(rows, batch_size=args.batch_size, quarantine_dir=q_dir)
    with open(args.output, "w") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"-> {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
