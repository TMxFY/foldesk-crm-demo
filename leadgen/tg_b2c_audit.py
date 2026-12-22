#!/usr/bin/env python3
"""Strict second-pass B2C Auditor Gate before CRM campaign enrollment.

Reviews curated Telegram / news-discovered candidates deterministically and via a
second LLM auditor pass, blocking iGaming affiliates, retail traders without a
product, WB/Ozon fulfillment/cabinet managers, agencies/freelancers, and pure
B2B enterprise vendors before they touch campaigns #26/#27.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import requests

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

TIMEOUT = 45.0

_DECISION_MAKER_RE = re.compile(
    r"\b(?:founder|co-?founder|ceo|cmo|owner|cro|head\s+of\s+(?:growth|marketing)|"
    r"vp\s+(?:growth|marketing)|основатель|сооснователь|владелец|директор\s+по\s+маркетингу)\b",
    re.IGNORECASE,
)

_OWN_B2C_PRODUCT_RE = re.compile(
    r"(?:"
    r"\b(?:our|my)\s+(?:app|saas|brand|store|shop|platform|prop\s*firm)\b|"
    r"\b(?:mobile|ios|android|consumer|fitness|wellness|skincare|beauty|edtech|ai)\s+app\b|"
    r"строю\s+бренд|свой\s+бренд|собственн\w+\s+(?:бренд|приложен)|"
    r"apps\.apple\.com|play\.google\.com"
    r")",
    re.IGNORECASE,
)

_IGAMING_AFFILIATE_RE = re.compile(
    r"(?:"
    r"v\.?partners|i-?gaming\s+(?:affiliate|partner|offer|traffic|recruiter)|"
    r"\b(?:ftd|cpa\s+network|casino|betting|gambling|nutra\s+offers|bizop)\b|"
    r"(?:partner\w*|aff\w*|арбитраж\w*|партн[её]рк\w*).{0,40}(?:casino|gambl\w*|betting|гемблинг|беттинг|igaming|ftd)|"
    r"(?:ищу|hiring).{0,25}(?:aff\w*|медиабайер\w*|media\s*buyer).{0,25}(?:igaming|ftd|казино)"
    r")",
    re.IGNORECASE,
)

_RETAIL_TRADER_SIGNAL_RE = re.compile(
    r"(?:"
    r"\b(?:mql4|mql5|mt4|mt5|expert\s+advisor)\b|"
    r"(?:passed?|fail\w*|funded|evaluation|payout)\s+(?:phase|challenge|account)|"
    r"(?:ftmo|5ers|the5ers|fundednext|topstep)\s+(?:payout|rules|account|challenge)"
    r")",
    re.IGNORECASE,
)

_TRADING_PRODUCT_OWNER_RE = re.compile(
    r"\b(?:prop\s*firm|brokerage|trading\s+(?:app|platform|terminal)|wallet|exchange)\b",
    re.IGNORECASE,
)

_FULFILLMENT_OR_MP_MANAGER_RE = re.compile(
    r"(?:"
    r"\b(?:fulfillment|fulfilment|3pl|prep\s*center|cargo)\b|"
    r"фулфилмент|карго\s+доставк|"
    r"(?:менеджер|веду|ведение|помощниц[ау]|специалист|продвижение)\s+(?:кабинет\w*\s+)?(?:wb|вб|wildberries|ozon|озон)|"
    r"(?:wb|вб|wildberries|ozon|озон)\s+менеджер"
    r")",
    re.IGNORECASE,
)

_AGENCY_OR_FREELANCER_RE = re.compile(
    r"(?:"
    r"\b(?:marketing|digital|smm|seo|pr|creative|design|web|dev|outsource|ugc)\s+agency\b|"
    r"\bfractional\s+cmo\b|\bfreelance\w*\b|\bweb\s+studio\b|\bsmm\s+specialist\b|"
    r"\b(?:3d|motion)\s+(?:designer|artist|generalist)\b|"
    r"\[for\s+hire\]|looking\s+for\s+(?:work|clients|projects)|"
    r"(?:маркетингов\w+|рекламн\w+|диджитал|smm|pr|seo)\s+агентств\w*|"
    r"сайты?\s+под\s+ключ|фрилансер|таргетолог|авитолог|риелтор|"
    r"услуги\s+(?:по\s+)?(?:маркетингу|настройке\s+рекламы|созданию\s+сайтов|smm|дизайну)"
    r")",
    re.IGNORECASE,
)

_PURE_B2B_ENTERPRISE_RE = re.compile(
    r"(?:"
    r"\b(?:b2b\s+saas|enterprise\s+software|erp|1c|bitrix24|amocrm)\b|"
    r"\b(?:merchant\s+processing|payment\s+gateway|chargeback\s+prevention|company\s+registration|incorporation)\b|"
    r"\b(?:ai\s+employees?\s+for\s+business|whatsapp\s+business\s+api)\b|"
    r"(?:внедрени\w+|автоматизаци\w+|разработк\w+).{0,25}(?:1с|1c|битрикс|amocrm|erp)|"
    r"ии-?(?:сотрудник\w*|агент\w*)\s+для\s+бизнеса|интернет-эквайринг|b2b[- ]продажи"
    r")",
    re.IGNORECASE,
)

AUDIT_SYSTEM_PROMPT = """You are the strict Final B2C Auditor Guard for SoftUGC before any candidate enters live outreach campaigns #26 (RU) and #27 (EN).

Your job is to catch false positives that slipped past Stage 1 enrichment/qualification.
Inspect the ENTIRE candidate card (name, username, bio, personal_channel, sample, group, source, project, project_url, what_they_do, founder_evidence, step1_text).

APPROVE (approve: true, confidence >= 70) ONLY IF the candidate is a decision-maker (Founder, Co-founder, CEO, CMO, Owner, Head of Growth/Marketing) of an OWN consumer/prosumer B2C product that sells to end users or consumers and benefits from mass short-form organic UGC/Reels/TikTok/Shorts:
- Consumer/prosumer mobile apps (iOS/Android), consumer AI apps or consumer AI bots, edtech/fitness/wellness/astrology/productivity apps.
- Consumer E-com / D2C brands (Shopify, Amazon, Wildberries own brand founder/seller building their own consumer brand, skincare, supplements, beauty, apparel, telehealth D2C).
- B2C Fintech / consumer wallets / B2C crypto exchanges / prop-trading firm OWNERS.
- Note: Well-known or verified B2C founders (including from news launches / founder evidence / personal_channel / App Store links / sample context) SHOULD be approved even if their Telegram bio itself is short or sparse!

REJECT (approve: false) ANY of:
1. iGaming / gambling / betting affiliate managers or FTD traffic recruiters (e.g. V.Partners, CPA networks).
2. Retail traders or prop-firm customers asking about payouts, evaluations, EA/MQL5/MT4/MT5 bots without owning a trading product/platform.
3. Marketplace cabinet managers (WB/Ozon manager), fulfillment/3PL/cargo logistics providers, or wholesale clearance middlemen without their own consumer brand.
4. Agencies, PR/SMM/SEO/web studios, fractional CMOs, 3D/motion designers, freelancers, or consultants ("мы делаем сайты/ботов/рекламу под ключ") without an own B2C consumer product.
5. Pure B2B enterprise software, 1C/Bitrix/amoCRM integrators, merchant acquiring/payment processors, or B2B AI automation agencies ("ИИ-сотрудники для бизнеса").
6. Casual commenters or students without evidence of owning/running a consumer product.

Respond with STRICT JSON only — a JSON array in the EXACT same order as input:
[{"approve": true|false, "confidence": 0..100, "reason": "short <= 60 chars reason"}, ...]
No markdown, no commentary outside the JSON array."""


def deterministic_b2c_audit_reject_reason(row: Mapping[str, Any]) -> str:
    """Return a non-empty reject code if a candidate unmistakably violates B2C ICP."""
    bio = str(row.get("bio") or "").strip()
    pc = str(row.get("personal_channel") or "").strip()
    sample = str(row.get("sample") or "").strip()
    proj = str(row.get("project") or row.get("company") or "").strip()
    what = str(row.get("what_they_do") or "").strip()
    ev = str(row.get("founder_evidence") or "").strip()
    purl = str(row.get("project_url") or row.get("url") or "").strip()

    blob = "\n".join(x for x in (bio, pc, sample, proj, what, ev, purl) if x)
    profile_blob = "\n".join(x for x in (bio, pc, proj, what) if x)
    if not blob:
        return ""

    has_own_b2c = bool(_OWN_B2C_PRODUCT_RE.search(profile_blob) or _OWN_B2C_PRODUCT_RE.search(blob))
    is_dm = bool(_DECISION_MAKER_RE.search(profile_blob) or row.get("role") in ("Founder", "Marketing"))

    if _IGAMING_AFFILIATE_RE.search(blob):
        return "igaming_affiliate"

    if _FULFILLMENT_OR_MP_MANAGER_RE.search(blob) and not _OWN_B2C_PRODUCT_RE.search(bio):
        return "fulfillment_or_mp_manager"

    if _RETAIL_TRADER_SIGNAL_RE.search(blob) and not (_TRADING_PRODUCT_OWNER_RE.search(profile_blob) and is_dm):
        return "retail_trader_no_product"

    if _AGENCY_OR_FREELANCER_RE.search(profile_blob) and not has_own_b2c:
        return "agency_or_freelancer"

    if _PURE_B2B_ENTERPRISE_RE.search(profile_blob) and not has_own_b2c:
        return "pure_b2b_enterprise"

    return ""


def _candidate_view(idx: int, row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "n": idx,
        "name": str(row.get("name") or "")[:100],
        "username": str(row.get("username") or "")[:64],
        "group": str(row.get("group") or "")[:64],
        "source": str(row.get("source") or row.get("lead_source") or "")[:40],
        "role": str(row.get("role") or "")[:40],
        "category": str(row.get("category") or "")[:50],
        "bio": str(row.get("bio") or "")[:360],
        "personal_channel": str(row.get("personal_channel") or "")[:240],
        "sample": str(row.get("sample") or "")[:260],
        "project": str(row.get("project") or row.get("company") or "")[:100],
        "project_url": str(row.get("project_url") or row.get("url") or "")[:180],
        "what_they_do": str(row.get("what_they_do") or "")[:200],
        "founder_evidence": str(row.get("founder_evidence") or "")[:260],
        "step1_text": str(row.get("step1_text") or row.get("first_touch") or "")[:320],
    }


def _call_audit_llm(batch: list[Mapping[str, Any]], model: str, timeout: float = TIMEOUT) -> list[dict[str, Any]]:
    api_key, eff_base = relay_endpoint()
    if not api_key and not is_kie_configured():
        api_key = (os.getenv("RELAYFAST_API_KEY") or os.getenv("LLM_API_KEY") or "").strip()
        if not eff_base:
            eff_base = (os.getenv("LLM_BASE_URL") or "https://relay.fast/v1").rstrip("/")
    req_model = resolve_model(model, eff_base) if is_kie_configured() else model
    if not api_key:
        raise RuntimeError("LLM API key not configured for B2C audit")
    payload = {
        "model": req_model,
        "messages": [
            {"role": "system", "content": AUDIT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(
                    [_candidate_view(i, r) for i, r in enumerate(batch)],
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0,
    }
    resp = requests.post(
        completions_url(req_model, eff_base),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SoftUGC-Leadgen-Audit/1.0",
        },
        json=payload,
        timeout=(min(5.0, float(timeout)), float(timeout)),
    )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError(f"non-dict response: {str(data)[:160]}")
    gw_err = extract_gateway_error(data)
    if gw_err is not None:
        err_code, err_msg = gw_err
        syn = requests.Response()
        syn.status_code = err_code
        syn._content = json.dumps(data, ensure_ascii=False).encode("utf-8")
        raise requests.HTTPError(f"{err_code}: {err_msg[:200]}", response=syn)
    choices = data.get("choices") or []
    msg = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    raw_content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(raw_content, str) or not raw_content.strip():
        raise ValueError("empty B2C audit LLM response")
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_content.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\[.*\]", content, flags=re.DOTALL)
    if not m:
        raise ValueError(f"no JSON array in B2C audit response: {content[:200]}")
    parsed = json.loads(m.group(0))
    if not isinstance(parsed, list):
        raise ValueError("parsed B2C audit response is not a list")
    return parsed


def _call_audit_llm_retry(batch: list[Mapping[str, Any]], *, model: str | None = None) -> list[dict[str, Any]]:
    models = [model] if model else list(chain())
    last_exc: Exception | None = None
    for idx, mdl in enumerate(models):
        try:
            res = _call_audit_llm(batch, str(mdl), timeout=min(TIMEOUT, 35.0) if len(models) > 1 else TIMEOUT)
            if len(res) != len(batch):
                raise ValueError(f"audit length mismatch: expected {len(batch)}, got {len(res)}")
            return res
        except Exception as exc:
            last_exc = exc
            note_failure(str(mdl), exc)
            if is_billing_or_quota_error(exc):
                break
            if idx + 1 < len(models):
                print(f"[tg_b2c_audit] retry fallback model after {mdl}: {exc}", file=sys.stderr)
    if last_exc is not None:
        raise last_exc
    return [{"approve": True, "confidence": 80, "reason": "no_models"} for _ in batch]


def _append_quarantine(quarantine_path: Path | None, rows: Iterable[Mapping[str, Any]]) -> None:
    items = list(rows)
    if quarantine_path is None or not items:
        return
    qpath = Path(quarantine_path)
    qpath.parent.mkdir(parents=True, exist_ok=True)
    with open(qpath, "a", encoding="utf-8") as fh:
        for row in items:
            fh.write(json.dumps(dict(row), ensure_ascii=False) + "\n")


def audit_b2c_candidates(
    rows: Iterable[Mapping[str, Any]],
    *,
    model: str | None = None,
    quarantine_path: Path | str | None = None,
    use_llm: bool = True,
    batch_size: int = 10,
    min_confidence: int = 70,
    llm_caller: Callable[[list[Mapping[str, Any]]], list[Mapping[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run deterministic + optional LLM second-opinion audit on curated B2C rows."""
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    det_survivors: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for raw in rows or ():
        if not isinstance(raw, Mapping):
            continue
        row = dict(raw)
        det_reason = deterministic_b2c_audit_reject_reason(row)
        if det_reason:
            row["audit_reason"] = f"deterministic:{det_reason}"
            row["audited_at"] = now_iso
            rejected.append(row)
        else:
            det_survivors.append(row)

    if not det_survivors:
        _append_quarantine(Path(quarantine_path) if quarantine_path else None, rejected)
        return [], rejected

    if not use_llm and llm_caller is None:
        _append_quarantine(Path(quarantine_path) if quarantine_path else None, rejected)
        return det_survivors, rejected

    approved: list[dict[str, Any]] = []
    if (
        llm_caller is None
        and _is_d2_configured is not None
        and _d2_filter_b2c_leads_batch is not None
        and _is_d2_configured()
        and os.getenv("GEMINI_DECISION_AUDIT", "1") != "0"
    ):
        d2_kept, d2_rej, _d2_stats = _d2_filter_b2c_leads_batch(det_survivors, mode="audit")
        for r_bad in d2_rej:
            r_bad["audit_status"] = "rejected"
            r_bad["audit_reason"] = (
                f"gemini_decision2:b2c={r_bad.get('decision2_b2c_prob')}:anti={r_bad.get('decision2_anti_icp_prob')}:tier={r_bad.get('decision2_tier')}"
            )
            r_bad["audited_at"] = now_iso
            rejected.append(r_bad)
        fallback_rows: list[dict[str, Any]] = []
        for r_ok in d2_kept:
            if r_ok.get("decision2_error"):
                fallback_rows.append(r_ok)
            else:
                prob = float(r_ok.get("decision2_b2c_prob") or 0.0)
                r_ok["audit_status"] = "approved_decision2"
                r_ok["audit_confidence"] = max(0, min(100, int(round(prob * 100))))
                r_ok["audit_reason"] = f"decision2_tier={r_ok.get('decision2_tier')}"
                r_ok["audited_at"] = now_iso
                approved.append(r_ok)
        det_survivors = fallback_rows
        if not det_survivors:
            _append_quarantine(Path(quarantine_path) if quarantine_path else None, rejected)
            return approved, rejected

    caller = llm_caller or (lambda chunk: _call_audit_llm_retry(chunk, model=model))
    bsize = max(1, int(batch_size))
    conf_floor = max(0, int(min_confidence))

    for start in range(0, len(det_survivors), bsize):
        chunk = det_survivors[start : start + bsize]
        try:
            verdicts = caller(chunk)
            if not isinstance(verdicts, list) or len(verdicts) != len(chunk):
                raise ValueError("audit llm caller returned mismatched verdict count")
        except Exception as exc:
            print(
                f"[tg_b2c_audit] LLM pass degraded ({exc}); keeping {len(chunk)} deterministic-approved row(s)",
                file=sys.stderr,
            )
            for r in chunk:
                r["audit_status"] = "deterministic_only"
                r["audited_at"] = now_iso
                approved.append(r)
            continue

        for r, v in zip(chunk, verdicts):
            vmap = v if isinstance(v, Mapping) else {}
            ok = bool(vmap.get("approve"))
            try:
                conf = int(vmap.get("confidence") or 0)
            except (TypeError, ValueError):
                conf = 0
            reason = str(vmap.get("reason") or "").strip() or ("approved" if ok else "llm_rejected")
            if ok and conf >= conf_floor:
                r["audit_status"] = "approved"
                r["audit_confidence"] = conf
                r["audit_reason"] = reason
                r["audited_at"] = now_iso
                approved.append(r)
            else:
                r["audit_status"] = "rejected"
                r["audit_confidence"] = conf
                r["audit_reason"] = f"llm:{reason}"
                r["audited_at"] = now_iso
                rejected.append(r)

    _append_quarantine(Path(quarantine_path) if quarantine_path else None, rejected)
    return approved, rejected


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Strict second-pass B2C Auditor Gate")
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--quarantine", default="")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--batch-size", type=int, default=10)
    ap.add_argument("--min-confidence", type=int, default=70)
    args = ap.parse_args(argv)

    in_path = Path(args.input)
    rows: list[dict[str, Any]] = []
    if in_path.is_file():
        for line in in_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
            except json.JSONDecodeError:
                continue

    has_key = bool(
        (os.getenv("RELAYFAST_API_KEY") or os.getenv("LLM_API_KEY") or "").strip()
        or relay_endpoint()[0]
        or is_kie_configured()
    )
    approved, rejected = audit_b2c_candidates(
        rows,
        quarantine_path=args.quarantine or None,
        use_llm=(not args.no_llm) and has_key,
        batch_size=args.batch_size,
        min_confidence=args.min_confidence,
    )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    tmp_out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in approved)
        + ("\n" if approved else ""),
        encoding="utf-8",
    )
    tmp_out.replace(out_path)
    print(
        f"[tg_b2c_audit] approved={len(approved)} rejected={len(rejected)} -> {out_path}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
