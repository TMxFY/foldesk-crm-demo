#!/usr/bin/env python3
"""Gemini Decision 2 (Decisions API) ultra-low-cost B2C classifier client.

Evaluates candidate Telegram/news leads and discovered chats using Google's
zero-output-token Decisions API (`gemini-decision-2` at $0.10 / 1M input tokens,
$0 output tokens) before passing survivors to Claude for name/copy work.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import json
import os
from typing import Any

import requests

DEFAULT_DECISION_MODEL = os.getenv("GEMINI_DECISION_MODEL", "gemini-decision-2")
DECISIONS_API_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"

B2C_LEAD_QUESTIONS: dict[str, dict[str, Any]] = {
    "is_b2c_decision_maker": {
        "type": "noul",
        "instructions": (
            "Is this person a Founder, Co-founder, CEO, CMO, Owner, or Growth/Marketing lead "
            "of their OWN consumer or prosumer B2C product (mobile app, consumer AI app/bot, "
            "D2C/E-com consumer brand, B2C fintech/wallet/prop-firm owner, or consumer edtech/fitness/wellness)? "
            "Reject students, commenters, freelancers, agencies, and retail traders without an own product."
        ),
    },
    "is_anti_icp_leak": {
        "type": "noul",
        "instructions": (
            "Does this profile belong to ANY forbidden/anti-ICP category for SoftUGC: "
            "agency/SMM/SEO/PR/web/design/3D studio, freelancer, OFM/OnlyFans VA or model agency, "
            "iGaming/casino/betting affiliate/FTD recruiter, retail prop-firm trader without owning a trading platform, "
            "Wildberries/Ozon cabinet manager or fulfillment/3PL/cargo service, or pure B2B enterprise/1C/Bitrix/merchant-acquiring vendor?"
        ),
    },
    "b2c_category": {
        "type": "choice",
        "instructions": "Select the best product vertical for this candidate.",
        "criteria": {
            "saas_ai_app": "Consumer/prosumer mobile app, web app, AI app, consumer Telegram bot, creator tool.",
            "ecom_d2c": "Consumer e-commerce or D2C brand (Shopify, Amazon, Wildberries/Ozon own consumer brand, skincare, supplements, apparel, telehealth).",
            "fintech_prop": "Consumer fintech, B2C crypto wallet/exchange, payment app, or prop-trading firm/platform owner.",
            "edtech_wellness": "Consumer education app, language/medical learning app, fitness, wellness, coaching product.",
            "non_b2c": "Agency, freelancer, OFM, iGaming affiliate, retail trader, fulfillment/manager, pure B2B enterprise/dev infra, or insufficient signal.",
        },
    },
    "icp_tier": {
        "type": "score",
        "instructions": "Rate commercial SoftUGC B2C fit (500-1500+ reels/mo organic UA buyer) on a 0..4 scale.",
        "criteria": [
            "Tier 0: Noise, anti-ICP, agency, OFM, B2B enterprise, iGaming affiliate, or retail trader.",
            "Tier 1: Ambiguous profile or casual chatter without clear product ownership.",
            "Tier 2: Small or borderline consumer product / marketplace seller with modest scale.",
            "Tier 3: Solid B2C/prosumer founder or growth lead with an own monetized product or app.",
            "Tier 4: High-LTV B2C whale (clear consumer app, D2C brand, fintech, paid ads, or strong founder proof).",
        ],
    },
}

B2C_CHAT_QUESTIONS: dict[str, dict[str, Any]] = {
    "is_b2c_founder_chat": {
        "type": "noul",
        "instructions": (
            "Does this Telegram group or channel attract B2C/prosumer product founders, mobile app developers/marketers, "
            "D2C e-commerce/Shopify/marketplace brand owners, consumer AI builders, or B2C fintech/prop-firm owners?"
        ),
    },
    "is_spam_b2b_or_ofm_chat": {
        "type": "noul",
        "instructions": (
            "Is this primarily an OFM/OnlyFans chat, iGaming/casino affiliate chat, freelance/job board, "
            "fulfillment/cargo/MP-manager service chat, airdrop/signal spam group, or pure B2B agency/1C/Bitrix chat?"
        ),
    },
}


def get_gemini_api_key() -> str:
    """Return configured Gemini Developer API key from environment."""
    return (
        os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or ""
    ).strip()


def is_gemini_decision_configured() -> bool:
    """Return True if a Gemini API key is configured for Decisions API calls."""
    return bool(get_gemini_api_key())


def evaluate_decision(
    input_text: str,
    questions: Mapping[str, Mapping[str, Any]],
    *,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float = 15.0,
    http_post=None,
) -> dict[str, Any]:
    """Call Google Gemini Decisions API (`gemini-decision-2`) over REST."""
    key = (api_key if api_key is not None else get_gemini_api_key()).strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY / GOOGLE_API_KEY not configured")
    clean_input = str(input_text or "").strip()
    if not clean_input:
        raise ValueError("input_text must not be empty")
    eff_model = (model or DEFAULT_DECISION_MODEL or "gemini-decision-2").strip()
    poster = http_post or requests.post
    resp = poster(
        DECISIONS_API_URL,
        headers={
            "x-goog-api-key": key,
            "Content-Type": "application/json",
        },
        json={
            "model": eff_model,
            "input": clean_input,
            "questions": dict(questions),
        },
        timeout=float(timeout),
    )
    status = int(getattr(resp, "status_code", 0) or 0)
    if status != 200:
        body_snip = str(getattr(resp, "text", "") or "")[:240]
        raise RuntimeError(f"Decisions API HTTP {status}: {body_snip}")
    data = resp.json()
    if not isinstance(data, dict) or not isinstance(data.get("answers"), Mapping):
        raise ValueError(f"Malformed Decisions API response: {str(data)[:200]}")
    return data


def _format_lead_card(row: Mapping[str, Any]) -> str:
    fields = {
        "name": str(row.get("name") or "")[:100],
        "username": str(row.get("username") or "")[:64],
        "group": str(row.get("group") or "")[:64],
        "source": str(row.get("source") or row.get("lead_source") or "")[:40],
        "role": str(row.get("role") or "")[:40],
        "niche": str(row.get("niche") or row.get("category") or "")[:60],
        "project": str(row.get("project") or row.get("company") or "")[:120],
        "project_url": str(row.get("project_url") or row.get("url") or row.get("site") or "")[:180],
        "bio": str(row.get("bio") or "")[:400],
        "personal_channel": str(row.get("personal_channel") or "")[:260],
        "sample": str(row.get("sample") or "")[:280],
        "what_they_do": str(row.get("what_they_do") or "")[:220],
        "founder_evidence": str(row.get("founder_evidence") or "")[:280],
    }
    compact = {k: v for k, v in fields.items() if v}
    return json.dumps(compact, ensure_ascii=False)


def score_b2c_lead_decision(
    row: Mapping[str, Any],
    *,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float = 15.0,
    http_post=None,
) -> dict[str, Any]:
    """Evaluate a single lead candidate via Gemini Decision 2 (zero output tokens)."""
    data = evaluate_decision(
        _format_lead_card(row),
        B2C_LEAD_QUESTIONS,
        model=model,
        api_key=api_key,
        timeout=timeout,
        http_post=http_post,
    )
    answers = data.get("answers") or {}
    a_b2c = answers.get("is_b2c_decision_maker") or {}
    a_anti = answers.get("is_anti_icp_leak") or {}
    a_cat = answers.get("b2c_category") or {}
    a_tier = answers.get("icp_tier") or {}

    is_b2c_prob = float(a_b2c.get("noul") or 0.0)
    anti_icp_prob = float(a_anti.get("noul") or 0.0)
    category = str(a_cat.get("choice") or "non_b2c").strip() or "non_b2c"
    icp_tier_score = float(a_tier.get("score") or 0.0)
    confidence = float(a_cat.get("confidence") or a_b2c.get("confidence") or is_b2c_prob)
    usage = data.get("usage") or {}
    input_tokens = int(usage.get("total_input_tokens") or 0)

    pass_sieve = (is_b2c_prob >= 0.45) and (anti_icp_prob < 0.55) and (category != "non_b2c")
    pass_audit = (
        (is_b2c_prob >= 0.65)
        and (anti_icp_prob <= 0.30)
        and (icp_tier_score >= 2.2)
        and (category != "non_b2c")
    )
    return {
        "ok": True,
        "is_b2c_prob": round(is_b2c_prob, 4),
        "anti_icp_prob": round(anti_icp_prob, 4),
        "category": category,
        "icp_tier_score": round(icp_tier_score, 4),
        "confidence": round(confidence, 4),
        "input_tokens": input_tokens,
        "pass_sieve": pass_sieve,
        "pass_audit": pass_audit,
    }


def filter_b2c_leads_batch(
    rows: Sequence[Mapping[str, Any]],
    *,
    mode: str = "sieve",
    max_workers: int = 12,
    model: str | None = None,
    api_key: str | None = None,
    http_post=None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Concurrently score leads via Gemini Decision 2, failing open per-row on errors."""
    items = [dict(r) for r in (rows or ()) if isinstance(r, Mapping)]
    stats = {"evaluated": 0, "kept": 0, "dropped": 0, "degraded": 0, "input_tokens": 0}
    if not items:
        return [], [], stats

    pass_field = "pass_audit" if str(mode or "sieve").strip().lower() == "audit" else "pass_sieve"
    workers = max(1, min(int(max_workers or 12), len(items)))

    def _eval_one(row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            verdict = score_b2c_lead_decision(
                row,
                model=model,
                api_key=api_key,
                http_post=http_post,
            )
            return row, verdict
        except Exception as exc:
            return row, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    if workers == 1:
        evaluated = [_eval_one(r) for r in items]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            evaluated = list(pool.map(_eval_one, items))

    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for row, verdict in evaluated:
        stats["evaluated"] += 1
        if not verdict.get("ok"):
            stats["degraded"] += 1
            row["decision2_error"] = str(verdict.get("error") or "unknown")
            kept.append(row)
            stats["kept"] += 1
            continue

        row["decision2_b2c_prob"] = verdict["is_b2c_prob"]
        row["decision2_anti_icp_prob"] = verdict["anti_icp_prob"]
        row["decision2_category"] = verdict["category"]
        row["decision2_tier"] = verdict["icp_tier_score"]
        stats["input_tokens"] += int(verdict.get("input_tokens") or 0)

        if verdict.get(pass_field):
            kept.append(row)
            stats["kept"] += 1
        else:
            dropped.append(row)
            stats["dropped"] += 1

    return kept, dropped, stats


def score_b2c_chat_decision(
    handle: str,
    title: str,
    about: str,
    participants_count: int = 0,
    *,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float = 15.0,
    http_post=None,
) -> dict[str, Any]:
    """Evaluate whether a discovered Telegram group/channel is high-signal B2C."""
    card = json.dumps(
        {
            "handle": str(handle or "").strip().lstrip("@"),
            "title": str(title or "").strip()[:120],
            "about": str(about or "").strip()[:320],
            "participants_count": int(participants_count or 0),
        },
        ensure_ascii=False,
    )
    try:
        data = evaluate_decision(
            card,
            B2C_CHAT_QUESTIONS,
            model=model,
            api_key=api_key,
            timeout=timeout,
            http_post=http_post,
        )
        answers = data.get("answers") or {}
        is_b2c_prob = float((answers.get("is_b2c_founder_chat") or {}).get("noul") or 0.0)
        anti_prob = float((answers.get("is_spam_b2b_or_ofm_chat") or {}).get("noul") or 0.0)
        pass_chat = (is_b2c_prob >= 0.55) and (anti_prob <= 0.35)
        return {
            "ok": True,
            "is_b2c_prob": round(is_b2c_prob, 4),
            "anti_prob": round(anti_prob, 4),
            "pass_chat": pass_chat,
        }
    except Exception as exc:
        return {
            "ok": False,
            "is_b2c_prob": 0.0,
            "anti_prob": 0.0,
            "pass_chat": True,
            "error": f"{type(exc).__name__}: {exc}",
        }
