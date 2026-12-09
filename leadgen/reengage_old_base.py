#!/usr/bin/env python3
"""Re-engage old non-OFM CRM outreach campaigns safely without Telethon session conflicts.

Pipeline:
1. Optional HTTP inbox sync (`POST /api/inbox/sync`) via `--base-url` (never opens `.session` files).
2. Reads recipients from old non-OFM campaigns (default `5,22,23`; skips any OFM campaign).
3. Classifies every recipient into exactly 1 of 5 mutually exclusive buckets:
   - `skip_replied`
   - `skip_read`
   - `skip_unverifiable_no_contact`
   - `never_sent_candidate`
   - `unread_sent_candidate`
4. Re-filters `never_sent_candidate` and `unread_sent_candidate` using the calibrated
   `tg_scrape_posters` filter (zero `typesafe_leads`) plus structured CRM business fit for
   legacy `База Все2` rows without URLs.
5. Generates clean `SoftUGC` sequences via `build_outreach_sequence` with `{{...}}` scrubbing
   and strict copy invariants (0 упоминаний запрещённого старого бренда, 0 em-dash `—` / `--`, language check).
6. Supports `--dry-run` (default: 0 DB writes, 0 HTTP DELETEs, JSON report with Rule 5 previews)
   and `--apply` (revokes unread outbox messages via HTTP DELETE with `--delete-delay` and
   stops on 429/FloodWait, then populates paused EN/RU re-engagement campaigns without
   dedup leaks or touching `kv_settings.outreach_autopilot_enabled`).
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

import requests

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from app.db import DEFAULT_DB, as_dict, connect, locked_conn, safe_int, utc_now
from app.hygiene import is_ofm_campaign_name

try:
    from leadgen.language_router import detect_lead_language
    from leadgen.outreach_copy import (
        _LEGACY_BRAND_RE,
        _looks_like_person_only,
        build_outreach_sequence,
        check_copy_language,
        sanitize_copy_text,
    )
    from leadgen.supply_side import (
        is_invalid_product_name,
        is_rejected_buyer_category,
        is_supply_side,
    )
    from leadgen.tg_enrich_leads import is_spam_shill
    from leadgen.tg_scrape_posters import (
        AI_APP_SIGNAL_RE,
        ECOM_SIGNAL_RE,
        ICP_KEYWORDS,
        PRODUCT_BUYER_SIGNAL_RE,
        WEB3_ALIVE_SIGNAL_RE,
        _SOLO_OR_EXPLICIT_NON_CLIENT_AGENCY_RE,
        _TRADER_COMMERCIAL_OVERRIDE_RE,
        categorize,
        classify_tier,
        detect_buyer_type,
        extract_product_links,
        is_hard_dropped_profile,
        is_match,
        score_tg_profile_signals,
    )
except ImportError:
    from language_router import detect_lead_language
    from outreach_copy import (
        _LEGACY_BRAND_RE,
        _looks_like_person_only,
        build_outreach_sequence,
        check_copy_language,
        sanitize_copy_text,
    )
    from supply_side import (
        is_invalid_product_name,
        is_rejected_buyer_category,
        is_supply_side,
    )
    from tg_enrich_leads import is_spam_shill
    from tg_scrape_posters import (
        AI_APP_SIGNAL_RE,
        ECOM_SIGNAL_RE,
        ICP_KEYWORDS,
        PRODUCT_BUYER_SIGNAL_RE,
        WEB3_ALIVE_SIGNAL_RE,
        _SOLO_OR_EXPLICIT_NON_CLIENT_AGENCY_RE,
        _TRADER_COMMERCIAL_OVERRIDE_RE,
        categorize,
        classify_tier,
        detect_buyer_type,
        extract_product_links,
        is_hard_dropped_profile,
        is_match,
        score_tg_profile_signals,
    )

logger = logging.getLogger(__name__)

DEFAULT_CAMPAIGN_IDS: tuple[int, ...] = (5, 22, 23)
TARGET_CAMPAIGN_EN = "SoftUGC — Реанимация EN (TG)"
TARGET_CAMPAIGN_RU = "SoftUGC — Реанимация RU (TG)"
DEFAULT_REPORT_PATH = (
    WORKTREE_ROOT / "data" / "leadgen_state" / "reengage_old_base_report.json"
)
USER_AGENT = "SoftUGC-Reengage/1.0"

ALL_BUCKETS: tuple[str, ...] = (
    "skip_replied",
    "skip_read",
    "skip_unverifiable_no_contact",
    "never_sent_candidate",
    "unread_sent_candidate",
)

_EMPTY_STRINGS = frozenset({"", "-", "none", "null", "n/a", "na", "nan", "нет"})
_BROKEN_PREP_PLACEHOLDER_RE = re.compile(
    r"\b(?:for|at|of|with|by|from|to|in|on|под|для|из|в|на)\s*\{\{[^}]*\}\}",
    re.IGNORECASE,
)
_BROKEN_DOUBLE_BRACE_RE = re.compile(r"\{\{[^}]*\}\}")
_BROKEN_DOTTED_BRACE_RE = re.compile(r"\{[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+\}")
_REGIONAL_BLOCK_ERR_RE = re.compile(
    r"(?:региональн|ограничени[ея]|region|geo|cis|peer[\s_]*flood|can'?t\s*write|"
    r"cannot\s*write|privacy|blocked|not\s+writable|forbidden|userprivacyrestricted)",
    re.IGNORECASE,
)
_EXCHANGE_OR_PLATFORM_RE = re.compile(
    r"\b(?:exchange|cex|бирж\w*|prop[\s-]*firm\w*|prop[\s-]*trad\w*|проп[\s-]*\w*|wallet|protocol|defi|broker)\b",
    re.IGNORECASE,
)
_STRUCTURED_CRM_ICP_RE = re.compile(
    r"\b(?:cex|бирж\w*|exchange|wallet|defi|web3|crypto|крипт\w*|e-?com\w*|d2c|dtc|"
    r"shopify|store|shop|brand|бренд\w*|магазин\w*|saas|b2b|ai|ии|app|platform|"
    r"платформ\w*|fintech|финтех\w*|edtech|healthtech|igaming|prop)\b",
    re.IGNORECASE,
)
_NON_BUYER_ROLES = frozenset({"Investor", "Community", "Creator/KOL", "Dev"})
_RU_PERSON_ONLY_RE = re.compile(r"^[А-ЯЁ][а-яё]{1,15}(?:\s+[А-ЯЁ][а-яё]{1,16}){0,2}$")
_INSUFFICIENT_INFO_RE = re.compile(
    r"(?:недостаточно\s+информации|нет\s+информации\s+о\s+продукте|"
    r"insufficient\s+information|i\s+can['’]?t\s+write\s+this\s+one|cloudflare\s+anti-bot)",
    re.IGNORECASE,
)
_RATE_LIMIT_TEXT_RE = re.compile(
    r"(?:flood[\s_]*wait|too\s+many\s+requests|rate\s+limit|wait\s+of\s+\d+\s+seconds?\s+is\s+required)",
    re.IGNORECASE,
)


def _fix_mojibake(value: Any) -> str:
    txt = str(value or "").strip()
    if not txt:
        return ""
    if "Ð" in txt or "Ñ" in txt:
        try:
            return txt.encode("latin1").decode("utf-8").strip()
        except (UnicodeEncodeError, UnicodeDecodeError) as exc:
            logger.debug("Mojibake decode skipped: %s", exc)
            return txt
    return txt


def strip_broken_placeholders(value: Any) -> str:
    """Remove broken CRM template placeholders such as `{{product.brand}}` cleanly."""
    raw = _fix_mojibake(value)
    if not raw:
        return ""
    cleaned = _BROKEN_PREP_PLACEHOLDER_RE.sub("", raw)
    cleaned = _BROKEN_DOUBLE_BRACE_RE.sub("", cleaned)
    cleaned = _BROKEN_DOTTED_BRACE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.;!?])", r"\1", cleaned)
    return cleaned.strip(" ,;-")


def _clean_field(value: Any) -> str:
    txt = _fix_mojibake(value)
    if txt.casefold() in _EMPTY_STRINGS:
        return ""
    return txt


def _normalize_username(raw: Any) -> str:
    txt = _clean_field(raw).lstrip("@").strip()
    if not txt or txt.casefold() in _EMPTY_STRINGS:
        return ""
    return txt


def _normalize_phone(raw: Any) -> str:
    txt = _clean_field(raw)
    if not txt:
        return ""
    digits = re.sub(r"\D", "", txt)
    if len(digits) < 5:
        return ""
    return txt


def _build_wa_url(phone: str) -> str | None:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 7:
        return None
    return f"https://wa.me/{digits}"


def _split_human_name(full_name: str) -> tuple[str, str]:
    cleaned = strip_broken_placeholders(full_name)
    if not cleaned:
        return "", ""
    parts = [p for p in re.split(r"\s+", cleaned) if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def _looks_like_any_person_name(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    if _RU_PERSON_ONLY_RE.fullmatch(s):
        return True
    return _looks_like_person_only(s)


def _table_columns(conn: Any, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r[1]) for r in rows}


def _parse_campaign_ids(raw: str | Sequence[int] | None) -> tuple[int, ...]:
    if raw is None:
        return DEFAULT_CAMPAIGN_IDS
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
        parsed = tuple(int(item) for item in items)
        return parsed or DEFAULT_CAMPAIGN_IDS
    parsed = tuple(int(item) for item in raw)
    return parsed or DEFAULT_CAMPAIGN_IDS


class CrmApiClient:
    """Thin HTTP client for CRM auth, inbox sync, and message revocation."""

    def __init__(
        self,
        base_url: str,
        *,
        username: str = "",
        password: str = "",
        api_token: str = "",
        timeout: float = 30.0,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = (username or "").strip() or "tim"
        self.password = (password or "").strip()
        self.api_token = (api_token or "").strip()
        self.timeout = float(timeout)
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            }
        )
        self._logged_in = False
        if self.api_token:
            self.session.headers.update(
                {
                    "Authorization": f"Bearer {self.api_token}",
                    "X-API-Key": self.api_token,
                }
            )

    def login(self) -> bool:
        if not self.password:
            return False
        resp = self.session.post(
            f"{self.base_url}/api/auth/login",
            json={"username": self.username, "password": self.password},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"CRM login failed with HTTP {resp.status_code}: {resp.text[:300]}"
            )
        payload = resp.json() if resp.content else {}
        token = str(payload.get("token") or "").strip()
        if token:
            self.session.headers.update(
                {
                    "Authorization": f"Bearer {token}",
                    "X-Foldesk-Token": token,
                }
            )
        self._logged_in = True
        return True

    def ensure_auth(self) -> None:
        if self.password and not self._logged_in and not self.api_token:
            self.login()

    def _request_with_reauth(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> requests.Response:
        self.ensure_auth()
        url = f"{self.base_url}{path}"
        eff_timeout = float(timeout if timeout is not None else self.timeout)
        resp = self.session.request(
            method, url, json=json_body, timeout=eff_timeout
        )
        if resp.status_code == 401 and self.password:
            self.login()
            resp = self.session.request(
                method, url, json=json_body, timeout=eff_timeout
            )
        return resp

    def sync_inbox(
        self,
        *,
        account_id: int | None = None,
        crm_only: bool = True,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"crm_only": bool(crm_only)}
        if account_id is not None and int(account_id) > 0:
            body["account_id"] = int(account_id)
        resp = self._request_with_reauth(
            "POST", "/api/inbox/sync", json_body=body, timeout=timeout
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"POST /api/inbox/sync failed with HTTP {resp.status_code}: {resp.text[:300]}"
            )
        data = resp.json() if resp.content else {}
        dialogs = data.get("dialogs")
        return {
            "ok": True,
            "status_code": resp.status_code,
            "synced": int(data.get("synced") or 0),
            "dialogs_count": len(dialogs) if isinstance(dialogs, list) else 0,
        }

    def delete_dialog_message(
        self, dialog_id: int, msg_id: int
    ) -> dict[str, Any]:
        # app/main.py defines `revoke: int = 1` (passes bool(int(revoke)) == True).
        path = f"/api/dialogs/{int(dialog_id)}/messages/{int(msg_id)}?revoke=1"
        try:
            resp = self._request_with_reauth("DELETE", path)
        except requests.RequestException as exc:
            err_txt = str(exc)
            logger.warning("DELETE %s request error: %s", path, err_txt)
            return {
                "ok": False,
                "status_code": 0,
                "rate_limited": bool(_RATE_LIMIT_TEXT_RE.search(err_txt)),
                "already_missing": False,
                "detail": err_txt[:300],
            }
        body_text = resp.text or ""
        rate_limited = bool(
            resp.status_code == 429 or _RATE_LIMIT_TEXT_RE.search(body_text)
        )
        ok = 200 <= resp.status_code < 300
        return {
            "ok": ok,
            "status_code": resp.status_code,
            "rate_limited": rate_limited,
            "already_missing": resp.status_code == 404,
            "detail": body_text[:300],
        }


def _collect_dialog_lookup(conn: Any) -> tuple[
    dict[int, dict[str, Any]],
    dict[int, list[dict[str, Any]]],
    dict[int, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[int, dict[str, Any]],
]:
    dlg_cols = _table_columns(conn, "dialogs")
    msg_cols = _table_columns(conn, "messages")
    read_outbox_col = (
        "COALESCE(d.read_outbox_max_id, 0) AS read_outbox_max_id"
        if "read_outbox_max_id" in dlg_cols
        else "0 AS read_outbox_max_id"
    )
    last_from_peer_col = (
        "COALESCE(d.last_from_peer, 0) AS last_from_peer"
        if "last_from_peer" in dlg_cols
        else "0 AS last_from_peer"
    )
    dlg_rows = conn.execute(
        f"""
        SELECT d.id, d.account_id, d.peer_type, d.peer_id, d.username, d.title,
               d.lead_id, d.phone, d.last_message_at,
               {last_from_peer_col}, {read_outbox_col}
        FROM dialogs d
        WHERE d.peer_type = 'user'
        ORDER BY d.last_message_at DESC, d.id DESC
        """
    ).fetchall()

    deleted_expr = (
        "CASE WHEN deleted_at IS NOT NULL AND trim(deleted_at) != '' THEN 1 ELSE 0 END"
        if "deleted_at" in msg_cols
        else "0"
    )
    msg_rows = conn.execute(
        f"""
        SELECT dialog_id, telegram_message_id, direction, {deleted_expr} AS is_deleted
        FROM messages
        ORDER BY id ASC
        """
    ).fetchall()
    msg_summary: dict[int, dict[str, Any]] = {}
    for mr in msg_rows:
        did = safe_int(mr["dialog_id"])
        if did is None:
            continue
        bucket = msg_summary.setdefault(
            did,
            {
                "in_count": 0,
                "out_count": 0,
                "all_out_tg_ids": [],
                "active_out_tg_ids": [],
            },
        )
        direction = str(mr["direction"] or "").strip().lower()
        tg_mid = safe_int(mr["telegram_message_id"], 0) or 0
        if direction == "in":
            bucket["in_count"] += 1
        elif direction == "out":
            bucket["out_count"] += 1
            if tg_mid > 0:
                bucket["all_out_tg_ids"].append(tg_mid)
                if not int(mr["is_deleted"] or 0):
                    bucket["active_out_tg_ids"].append(tg_mid)

    by_id: dict[int, dict[str, Any]] = {}
    by_lead_id: dict[int, list[dict[str, Any]]] = {}
    by_peer_id: dict[int, list[dict[str, Any]]] = {}
    by_uname: dict[str, list[dict[str, Any]]] = {}
    by_phone: dict[str, list[dict[str, Any]]] = {}

    for dr in dlg_rows:
        d = as_dict(dr)
        did = int(d["id"])
        d["msg_summary"] = msg_summary.get(
            did,
            {
                "in_count": 0,
                "out_count": 0,
                "all_out_tg_ids": [],
                "active_out_tg_ids": [],
            },
        )
        by_id[did] = d
        lid = safe_int(d.get("lead_id"))
        if lid is not None:
            by_lead_id.setdefault(lid, []).append(d)
        pid = safe_int(d.get("peer_id"))
        if pid is not None and pid > 0:
            by_peer_id.setdefault(pid, []).append(d)
        uname = _normalize_username(d.get("username")).lower()
        if uname:
            by_uname.setdefault(uname, []).append(d)
        phone = _normalize_phone(d.get("phone"))
        if phone:
            by_phone.setdefault(phone, []).append(d)

    accounts_by_id: dict[int, dict[str, Any]] = {}
    for ar in conn.execute(
        "SELECT id, status, health, provider, telegram_username, phone FROM accounts"
    ).fetchall():
        acc_d = as_dict(ar)
        accounts_by_id[int(acc_d["id"])] = acc_d

    return by_id, by_lead_id, by_peer_id, by_uname, by_phone, accounts_by_id


def _match_dialogs_for_recipient(
    rec: Mapping[str, Any],
    *,
    by_lead_id: Mapping[int, list[dict[str, Any]]],
    by_peer_id: Mapping[int, list[dict[str, Any]]],
    by_uname: Mapping[str, list[dict[str, Any]]],
    by_phone: Mapping[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    def _extend(items: Sequence[dict[str, Any]]) -> None:
        for item in items:
            did = int(item["id"])
            if did not in seen_ids:
                seen_ids.add(did)
                matched.append(item)

    lead_id = safe_int(rec.get("lead_id"))
    if lead_id is not None:
        _extend(by_lead_id.get(lead_id, ()))

    tg_uid = safe_int(rec.get("telegram_user_id"))
    if tg_uid is not None and tg_uid > 0:
        _extend(by_peer_id.get(tg_uid, ()))

    uname = _normalize_username(rec.get("username")).lower()
    if uname:
        _extend(by_uname.get(uname, ()))

    phone = _normalize_phone(rec.get("phone"))
    if phone:
        _extend(by_phone.get(phone, ()))

    pref_acc = safe_int(rec.get("sent_account_id")) or safe_int(
        rec.get("assigned_account_id")
    )
    if pref_acc is not None and len(matched) > 1:
        matched.sort(
            key=lambda d: (
                0 if safe_int(d.get("account_id")) == pref_acc else 1,
                0 if d["msg_summary"]["out_count"] > 0 else 1,
                -int(d["id"]),
            )
        )
    elif len(matched) > 1:
        matched.sort(
            key=lambda d: (
                0 if d["msg_summary"]["out_count"] > 0 else 1,
                -int(d["id"]),
            )
        )
    return matched


def _dialog_indicates_read(
    dlg: Mapping[str, Any],
    *,
    current_step: int,
) -> bool:
    outbox_max = int(dlg.get("read_outbox_max_id") or 0)
    if outbox_max <= 0:
        return False
    summary = dlg["msg_summary"]
    out_ids: list[int] = summary["all_out_tg_ids"]
    if out_ids:
        max_out_id = max(out_ids)
        return max_out_id <= outbox_max
    # No cached positive telegram_message_id rows on dialog: if peer read_outbox_max_id > 0
    # and we already sent at least one step, treat as read (never revoke).
    return current_step > 0


def _dialog_has_peer_reply(dlg: Mapping[str, Any]) -> bool:
    if dlg["msg_summary"]["in_count"] > 0:
        return True
    raw_lfp = dlg.get("last_from_peer")
    if isinstance(raw_lfp, bool):
        return raw_lfp
    if isinstance(raw_lfp, int):
        return raw_lfp == 1
    s = str(raw_lfp or "").strip().lower()
    return s in ("1", "true", "in")


def classify_recipient_bucket(
    rec: Mapping[str, Any],
    matched_dialogs: Sequence[Mapping[str, Any]],
) -> tuple[str, Mapping[str, Any] | None]:
    """Classify a single campaign recipient into exactly one of the 5 canonical buckets."""
    status = str(rec.get("status") or "").strip().lower()
    current_step = safe_int(rec.get("current_step"), 0) or 0
    last_sent_at = _clean_field(rec.get("last_sent_at"))
    read_at = _clean_field(rec.get("read_at"))

    if status == "replied" or any(
        _dialog_has_peer_reply(d) for d in matched_dialogs
    ):
        primary = matched_dialogs[0] if matched_dialogs else None
        return "skip_replied", primary

    primary_dlg = matched_dialogs[0] if matched_dialogs else None
    if read_at or any(
        _dialog_indicates_read(d, current_step=current_step) for d in matched_dialogs
    ):
        return "skip_read", primary_dlg

    uname = _normalize_username(rec.get("username"))
    phone = _normalize_phone(rec.get("phone"))
    tg_uid = safe_int(rec.get("telegram_user_id"))
    has_contact = bool(uname or phone or (tg_uid is not None and tg_uid > 0))
    if not has_contact:
        return "skip_unverifiable_no_contact", primary_dlg

    if current_step == 0 and not last_sent_at:
        return "never_sent_candidate", primary_dlg

    return "unread_sent_candidate", primary_dlg


def build_profile_blob(rec: Mapping[str, Any]) -> str:
    """Concatenate canonical recipient + lead profile fields for ICP filtering."""
    parts: list[str] = []
    for key in (
        "name",
        "company",
        "website",
        "category",
        "their_angle",
        "note",
        "lead_niche",
        "lead_url",
        "lead_note",
    ):
        val = _clean_field(rec.get(key))
        if val and val not in parts:
            parts.append(val)
    return "\n".join(parts).strip()


def evaluate_recipient_icp(
    rec: Mapping[str, Any],
    *,
    allow_no_site: bool = True,
) -> tuple[bool, str, dict[str, Any]]:
    """Run calibrated tg_scrape_posters filter (NO typesafe_leads) + structured CRM business fit."""
    profile_blob = build_profile_blob(rec)
    role = categorize(profile_blob)
    uname = _normalize_username(rec.get("username")).lower()
    company = strip_broken_placeholders(rec.get("company"))
    category = strip_broken_placeholders(rec.get("category") or rec.get("lead_niche"))
    their_angle = strip_broken_placeholders(rec.get("their_angle"))
    note = strip_broken_placeholders(rec.get("note") or rec.get("lead_note"))
    website = _clean_field(rec.get("website") or rec.get("lead_url"))

    meta_base: dict[str, Any] = {
        "role": role,
        "buyer_type": "buyer",
        "tier": "tier2_mass",
        "profile_quality_score": 0,
    }

    if uname and uname.endswith("bot"):
        return False, "rejected_non_icp:bot_username", meta_base

    if not profile_blob:
        return False, "rejected_non_icp:empty_profile", meta_base

    if is_spam_shill(profile_blob):
        return False, "rejected_non_icp:spam_shill", meta_base

    hard_dropped, hard_reason = is_hard_dropped_profile(profile_blob, sample="")
    if hard_dropped:
        return False, f"rejected_hard_drop:{hard_reason}", meta_base

    if is_rejected_buyer_category(category):
        return False, "rejected_non_icp:rejected_category", meta_base

    buyer_type = detect_buyer_type(profile_blob, "")
    meta_base["buyer_type"] = buyer_type

    if _INSUFFICIENT_INFO_RE.search(profile_blob):
        return False, "rejected_non_icp:insufficient_product_info", meta_base

    passed_strict = bool(
        is_match(profile_blob, role, sample="", allow_marketing_agencies=True)
    )
    passed = passed_strict
    reject_reason = ""

    if not passed and allow_no_site:
        if buyer_type == "agency":
            if _SOLO_OR_EXPLICIT_NON_CLIENT_AGENCY_RE.search(profile_blob):
                reject_reason = "rejected_non_icp:non_client_agency"
        elif is_supply_side(profile_blob):
            reject_reason = "rejected_non_icp:supply_side"

        if not reject_reason:
            if role in _NON_BUYER_ROLES and buyer_type != "agency":
                reject_reason = f"rejected_non_icp:non_buyer_role_{role}"
            elif role == "Trader":
                trader_commercial = bool(
                    _TRADER_COMMERCIAL_OVERRIDE_RE.search(profile_blob)
                )
                exchange_platform = bool(
                    buyer_type == "web3" and _EXCHANGE_OR_PLATFORM_RE.search(profile_blob)
                )
                if not (trader_commercial or exchange_platform):
                    reject_reason = "rejected_non_icp:non_buyer_role_Trader"

        if not reject_reason:
            product_links = extract_product_links(f"{website}\n{profile_blob}")
            has_valid_company = bool(
                company
                and not is_invalid_product_name(company)
                and not _looks_like_any_person_name(company)
            )
            has_structured_context = bool(their_angle or category or note)
            has_icp_signal = bool(
                buyer_type in {"agency", "web3", "ecom", "ai_app", "saas_b2b"}
                or ICP_KEYWORDS.search(profile_blob)
                or PRODUCT_BUYER_SIGNAL_RE.search(profile_blob)
                or ECOM_SIGNAL_RE.search(profile_blob)
                or WEB3_ALIVE_SIGNAL_RE.search(profile_blob)
                or AI_APP_SIGNAL_RE.search(profile_blob)
                or _STRUCTURED_CRM_ICP_RE.search(
                    f"{category} {their_angle} {note}".strip()
                )
            )
            if (has_valid_company or product_links) and has_structured_context and has_icp_signal:
                passed = True
            else:
                reject_reason = f"rejected_non_icp:role_{role}_no_buyer_fit"
    elif not passed:
        reject_reason = f"rejected_non_icp:role_{role}_strict_is_match_false"

    if not passed:
        return False, reject_reason, meta_base

    first_name, last_name = _split_human_name(_clean_field(rec.get("name")))
    bio_for_score = their_angle or note or category
    signals = score_tg_profile_signals(
        first_name=first_name,
        last_name=last_name,
        bio=bio_for_score,
        premium=False,
    )
    raw_name_clean = strip_broken_placeholders(rec.get("name"))
    name_is_company = bool(
        company and raw_name_clean and raw_name_clean.casefold() == company.casefold()
    )
    score_for_tier = (
        None if (name_is_company or not raw_name_clean) else int(signals["profile_quality_score"])
    )
    tier = classify_tier(
        profile_blob,
        role,
        "",
        buyer_type=buyer_type,
        profile_quality_score=score_for_tier,
    )
    meta_base["profile_quality_score"] = int(signals["profile_quality_score"])
    meta_base["tier"] = tier
    return True, "qualified", meta_base


def _detect_recipient_language(rec: Mapping[str, Any]) -> str:
    probe = {
        "name": strip_broken_placeholders(rec.get("name")),
        "company": strip_broken_placeholders(rec.get("company")),
        "website": _clean_field(rec.get("website")),
        "url": _clean_field(rec.get("lead_url")),
        "their_angle": strip_broken_placeholders(rec.get("their_angle")),
        "note": strip_broken_placeholders(rec.get("note") or rec.get("lead_note")),
        "source": "",
    }
    detected = detect_lead_language(probe)
    return "ru" if detected == "ru" else "en"


def _select_copy_profile(buyer_type: str, language: str) -> str:
    if buyer_type == "agency":
        return "agency_whitelabel_ru" if language == "ru" else "agency_whitelabel_en"
    return "whale_mass_ru" if language == "ru" else "whale_mass"


def _assert_clean_copy(text: str, *, expected_language: str, step_label: str) -> str:
    cleaned = sanitize_copy_text(text)
    if not cleaned:
        return ""
    if _LEGACY_BRAND_RE.search(cleaned):
        raise ValueError(f"{step_label} contains forbidden legacy brand")
    if "—" in cleaned or "--" in cleaned:
        raise ValueError(f"{step_label} contains forbidden dash punctuation")
    if "{{" in cleaned or "}}" in cleaned:
        raise ValueError(f"{step_label} contains unrendered placeholder braces")
    ok_lang, reason = check_copy_language(cleaned, expected_language)  # type: ignore[arg-type]
    if not ok_lang:
        raise ValueError(f"{step_label} failed language check ({expected_language}): {reason}")
    return cleaned


def generate_clean_recipient_copy(
    rec: Mapping[str, Any],
    *,
    buyer_type: str,
) -> dict[str, str]:
    """Generate validated SoftUGC Step 1..3 texts without `{{...}}`, запрещённого старого бренда, or em-dashes."""
    language = _detect_recipient_language(rec)
    copy_profile = _select_copy_profile(buyer_type, language)

    clean_lead = {
        "name": strip_broken_placeholders(rec.get("name")),
        "company": strip_broken_placeholders(rec.get("company")),
        "website": _clean_field(rec.get("website") or rec.get("lead_url")),
        "category": strip_broken_placeholders(rec.get("category") or rec.get("lead_niche")),
        "their_angle": strip_broken_placeholders(rec.get("their_angle")),
        "our_angle": strip_broken_placeholders(rec.get("our_angle")),
        "hook": strip_broken_placeholders(rec.get("hook")),
        "note": strip_broken_placeholders(rec.get("note") or rec.get("lead_note")),
        "provider": "telegram",
        "language": language,
    }
    seq = build_outreach_sequence(
        clean_lead,
        copy_profile=copy_profile,
        language=language,
        provider="telegram",
    )
    step1_text = _assert_clean_copy(
        seq.step1_text, expected_language=language, step_label="step1_text"
    )
    step2_text = _assert_clean_copy(
        seq.step2_text, expected_language=language, step_label="step2_text"
    )
    step3_text = _assert_clean_copy(
        seq.step3_text, expected_language=language, step_label="step3_text"
    )
    if not step1_text:
        raise ValueError("Generated step1_text is empty")

    return {
        "language": language,
        "copy_profile": copy_profile,
        "step1_text": step1_text,
        "step2_text": step2_text,
        "step3_text": step3_text,
        "clean_name": clean_lead["name"],
        "clean_company": clean_lead["company"],
        "clean_website": clean_lead["website"],
        "clean_category": clean_lead["category"],
        "clean_their_angle": clean_lead["their_angle"],
        "clean_our_angle": clean_lead["our_angle"],
        "clean_hook": clean_lead["hook"],
        "clean_note": clean_lead["note"],
    }


def _select_preview_samples(
    candidates: Sequence[Mapping[str, Any]],
    limit: int = 10,
) -> list[dict[str, Any]]:
    cap = max(1, int(limit))
    if not candidates:
        return []
    buckets: dict[str, list[Mapping[str, Any]]] = {
        "agency": [],
        "ru": [],
        "en_unread": [],
        "en_never": [],
    }
    for item in candidates:
        if item["buyer_type"] == "agency":
            buckets["agency"].append(item)
        elif item["language"] == "ru":
            buckets["ru"].append(item)
        elif item["bucket"] == "unread_sent_candidate":
            buckets["en_unread"].append(item)
        else:
            buckets["en_never"].append(item)

    chosen: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    order = ("en_unread", "en_never", "ru", "agency")
    while len(chosen) < cap:
        progressed = False
        for key in order:
            group = buckets[key]
            while group and int(group[0]["recipient_id"]) in seen_ids:
                group.pop(0)
            if group and len(chosen) < cap:
                pick = group.pop(0)
                seen_ids.add(int(pick["recipient_id"]))
                chosen.append(
                    {
                        "recipient_id": int(pick["recipient_id"]),
                        "campaign_id": int(pick["campaign_id"]),
                        "bucket": pick["bucket"],
                        "username": pick["username"],
                        "company": pick["company"],
                        "language": pick["language"],
                        "buyer_type": pick["buyer_type"],
                        "copy_profile": pick["copy_profile"],
                        "tier": pick["tier"],
                        "step1_text": pick["step1_text"],
                        "step2_text": pick["step2_text"],
                    }
                )
                progressed = True
        if not progressed:
            break
    return chosen


def _identity_keys(
    *,
    username: str | None,
    lead_id: int | None,
    telegram_user_id: int | None,
    phone: str | None,
) -> tuple[str, int | None, int | None, str]:
    uname = _normalize_username(username).lower()
    lid = safe_int(lead_id)
    tg_uid = safe_int(telegram_user_id)
    if tg_uid is not None and tg_uid <= 0:
        tg_uid = None
    ph = _normalize_phone(phone)
    return uname, lid, tg_uid, ph


def _ensure_reengage_campaign(
    conn: Any,
    *,
    name: str,
    language: str,
    copy_profile: str,
) -> int:
    row = conn.execute(
        "SELECT id, status FROM campaigns WHERE name = ? ORDER BY id ASC LIMIT 1",
        (name,),
    ).fetchone()
    now = utc_now()
    if row is not None:
        cid = int(row["id"])
        if str(row["status"] or "") != "paused":
            conn.execute(
                "UPDATE campaigns SET status = 'paused', updated_at = ? WHERE id = ?",
                (now, cid),
            )
        step_cnt = conn.execute(
            "SELECT COUNT(*) FROM campaign_steps WHERE campaign_id = ?",
            (cid,),
        ).fetchone()[0]
        if int(step_cnt or 0) == 0:
            for step_order, delay_hours, tmpl in (
                (1, 0, "{first_touch}"),
                (2, 48, "{followup_1}"),
                (3, 96, "{followup_2}"),
            ):
                conn.execute(
                    """
                    INSERT INTO campaign_steps (campaign_id, step_order, delay_hours, template_text, image_url, created_at)
                    VALUES (?, ?, ?, ?, NULL, ?)
                    """,
                    (cid, step_order, delay_hours, tmpl, now),
                )
        return cid

    from app.outreach import create_campaign

    created = create_campaign(
        conn,
        name=name,
        daily_limit=20,
        steps=[
            {"step_order": 1, "delay_hours": 0, "template_text": "{first_touch}"},
            {"step_order": 2, "delay_hours": 48, "template_text": "{followup_1}"},
            {"step_order": 3, "delay_hours": 96, "template_text": "{followup_2}"},
        ],
        status="paused",
        leadgen_enabled=False,
        leadgen_daily_quota=0,
        leadgen_sources=[],
        segment="b2b",
        language=language,
        copy_profile=copy_profile,
        exclude_from_airtable=0,
    )
    return int(created["id"])


def _load_existing_campaign_identities(
    conn: Any, campaign_id: int
) -> tuple[set[str], set[int], set[int], set[str]]:
    unames: set[str] = set()
    lead_ids: set[int] = set()
    tg_uids: set[int] = set()
    phones: set[str] = set()
    for r in conn.execute(
        "SELECT username, lead_id, telegram_user_id, phone FROM campaign_recipients WHERE campaign_id = ?",
        (int(campaign_id),),
    ).fetchall():
        uname, lid, tg_uid, ph = _identity_keys(
            username=r["username"],
            lead_id=r["lead_id"],
            telegram_user_id=r["telegram_user_id"],
            phone=r["phone"],
        )
        if uname:
            unames.add(uname)
        if lid is not None:
            lead_ids.add(lid)
        if tg_uid is not None:
            tg_uids.add(tg_uid)
        if ph:
            phones.add(ph)
    return unames, lead_ids, tg_uids, phones


def run_reengage_old_base(
    *,
    db_path: str | Path | None = None,
    campaign_ids: Sequence[int] | None = None,
    sync_inbox: bool = False,
    base_url: str = "",
    username: str = "",
    password: str = "",
    api_token: str = "",
    sync_account_id: int | None = None,
    apply: bool = False,
    delete_delay: float = 0.5,
    report_out: str | Path | None = None,
    preview_limit: int = 10,
    allow_no_site: bool = True,
    http_session: requests.Session | None = None,
) -> dict[str, Any]:
    """Scan old non-OFM campaigns, classify 5 buckets, filter ICP, and optionally revoke/re-enroll."""
    target_cids = _parse_campaign_ids(campaign_ids)
    eff_db_path = Path(db_path) if db_path else DEFAULT_DB
    if not eff_db_path.is_file():
        raise FileNotFoundError(f"CRM database not found: {eff_db_path}")

    eff_base_url = (base_url or "").strip().rstrip("/")
    eff_username = (username or os.environ.get("CRM_ADMIN_USERNAME", "tim")).strip() or "tim"
    eff_password = (password or os.environ.get("CRM_ADMIN_PASSWORD", "")).strip()
    eff_api_token = (api_token or os.environ.get("MCP_API_KEY", "")).strip()

    http_client: CrmApiClient | None = None
    if eff_base_url:
        http_client = CrmApiClient(
            eff_base_url,
            username=eff_username,
            password=eff_password,
            api_token=eff_api_token,
            session=http_session,
        )

    inbox_sync_result: dict[str, Any] = {"requested": bool(sync_inbox)}
    if sync_inbox:
        if http_client is None:
            inbox_sync_result["status"] = "skipped_no_base_url"
            logger.warning("--sync-inbox requested without --base-url; skipping HTTP sync")
        else:
            sync_info = http_client.sync_inbox(
                account_id=sync_account_id, crm_only=True
            )
            inbox_sync_result.update({"status": "ok", **sync_info})

    conn = connect(eff_db_path)
    try:
        ph_cids = ",".join("?" for _ in target_cids)
        camp_cols = _table_columns(conn, "campaigns")
        lg_sources_expr = (
            "leadgen_sources_json"
            if "leadgen_sources_json" in camp_cols
            else "'[]' AS leadgen_sources_json"
        )
        segment_expr = "segment" if "segment" in camp_cols else "'' AS segment"
        copy_prof_expr = (
            "copy_profile" if "copy_profile" in camp_cols else "'' AS copy_profile"
        )
        camp_rows = conn.execute(
            f"""
            SELECT id, name, status, {lg_sources_expr}, {segment_expr}, {copy_prof_expr}
            FROM campaigns
            WHERE id IN ({ph_cids})
            ORDER BY id ASC
            """,
            target_cids,
        ).fetchall()

        found_cids = {int(r["id"]) for r in camp_rows}
        missing_cids = [cid for cid in target_cids if cid not in found_cids]

        skipped_ofm: list[dict[str, Any]] = []
        active_camps: list[dict[str, Any]] = []
        for crow in camp_rows:
            camp = as_dict(crow)
            cname = str(camp.get("name") or "")
            is_ofm = is_ofm_campaign_name(
                cname, camp.get("leadgen_sources_json")
            ) or str(camp.get("segment") or "").strip().lower() == "ofm" or str(
                camp.get("copy_profile") or ""
            ).strip().lower() == "ofm"
            if is_ofm:
                skipped_ofm.append(
                    {
                        "campaign_id": int(camp["id"]),
                        "name": cname,
                        "reason": "ofm_campaign_excluded",
                    }
                )
                continue
            active_camps.append(camp)

        (
            _dlg_by_id,
            dlg_by_lead_id,
            dlg_by_peer_id,
            dlg_by_uname,
            dlg_by_phone,
            accounts_by_id,
        ) = _collect_dialog_lookup(conn)

        rec_cols = _table_columns(conn, "campaign_recipients")
        lead_cols = _table_columns(conn, "leads")
        read_at_expr = "cr.read_at" if "read_at" in rec_cols else "NULL AS read_at"
        lead_niche_expr = "l.niche AS lead_niche" if "niche" in lead_cols else "NULL AS lead_niche"
        lead_url_expr = "l.url AS lead_url" if "url" in lead_cols else "NULL AS lead_url"
        lead_note_expr = "l.note AS lead_note" if "note" in lead_cols else "NULL AS lead_note"

        bucket_totals: Counter[str] = Counter({b: 0 for b in ALL_BUCKETS})
        rejection_reasons: Counter[str] = Counter()
        per_campaign_stats: dict[str, dict[str, Any]] = {}

        protected_unames: set[str] = set()
        protected_lead_ids: set[int] = set()
        protected_tg_uids: set[int] = set()
        protected_phones: set[str] = set()

        raw_qualified_candidates: list[dict[str, Any]] = []

        for camp in active_camps:
            cid = int(camp["id"])
            camp_buckets: Counter[str] = Counter({b: 0 for b in ALL_BUCKETS})
            camp_stat: dict[str, Any] = {
                "campaign_id": cid,
                "name": str(camp.get("name") or ""),
                "total_recipients": 0,
                "buckets": {},
                "qualified_unread": 0,
                "qualified_never_sent": 0,
                "rejected_hard_drop": 0,
                "rejected_non_icp": 0,
            }

            rec_rows = conn.execute(
                f"""
                SELECT cr.*, {read_at_expr},
                       {lead_niche_expr}, {lead_url_expr}, {lead_note_expr}
                FROM campaign_recipients cr
                LEFT JOIN leads l ON l.id = cr.lead_id
                WHERE cr.campaign_id = ?
                ORDER BY cr.id ASC
                """,
                (cid,),
            ).fetchall()

            for rr in rec_rows:
                rec = as_dict(rr)
                camp_stat["total_recipients"] += 1
                matched_dlgs = _match_dialogs_for_recipient(
                    rec,
                    by_lead_id=dlg_by_lead_id,
                    by_peer_id=dlg_by_peer_id,
                    by_uname=dlg_by_uname,
                    by_phone=dlg_by_phone,
                )
                bucket, primary_dlg = classify_recipient_bucket(rec, matched_dlgs)
                camp_buckets[bucket] += 1
                bucket_totals[bucket] += 1

                if bucket in ("skip_replied", "skip_read"):
                    uname, lid, tg_uid, ph = _identity_keys(
                        username=rec.get("username"),
                        lead_id=rec.get("lead_id"),
                        telegram_user_id=rec.get("telegram_user_id"),
                        phone=rec.get("phone"),
                    )
                    if uname:
                        protected_unames.add(uname)
                    if lid is not None:
                        protected_lead_ids.add(lid)
                    if tg_uid is not None:
                        protected_tg_uids.add(tg_uid)
                    if ph:
                        protected_phones.add(ph)
                    continue

                if bucket not in ("never_sent_candidate", "unread_sent_candidate"):
                    continue

                ok_icp, icp_reason, icp_meta = evaluate_recipient_icp(
                    rec, allow_no_site=allow_no_site
                )
                if not ok_icp:
                    rejection_reasons[icp_reason] += 1
                    if icp_reason.startswith("rejected_hard_drop:"):
                        camp_stat["rejected_hard_drop"] += 1
                    else:
                        camp_stat["rejected_non_icp"] += 1
                    continue

                try:
                    copy_info = generate_clean_recipient_copy(
                        rec, buyer_type=str(icp_meta["buyer_type"])
                    )
                except ValueError as exc:
                    reason = f"rejected_non_icp:copy_guard_failed:{exc}"
                    rejection_reasons[reason] += 1
                    camp_stat["rejected_non_icp"] += 1
                    continue

                clean_uname = _normalize_username(rec.get("username"))
                clean_phone = _normalize_phone(rec.get("phone"))
                tg_uid = safe_int(rec.get("telegram_user_id"))
                if tg_uid is not None and tg_uid <= 0:
                    tg_uid = None
                lead_id = safe_int(rec.get("lead_id"))

                entry: dict[str, Any] = {
                    "recipient_id": int(rec["id"]),
                    "campaign_id": cid,
                    "bucket": bucket,
                    "lead_id": lead_id,
                    "telegram_user_id": tg_uid,
                    "username": clean_uname or None,
                    "phone": clean_phone or None,
                    "name": copy_info["clean_name"],
                    "company": copy_info["clean_company"],
                    "website": copy_info["clean_website"],
                    "category": copy_info["clean_category"],
                    "their_angle": copy_info["clean_their_angle"],
                    "our_angle": copy_info["clean_our_angle"],
                    "hook": copy_info["clean_hook"],
                    "note": copy_info["clean_note"],
                    "language": copy_info["language"],
                    "copy_profile": copy_info["copy_profile"],
                    "buyer_type": icp_meta["buyer_type"],
                    "role": icp_meta["role"],
                    "tier": icp_meta["tier"],
                    "profile_quality_score": icp_meta["profile_quality_score"],
                    "step1_text": copy_info["step1_text"],
                    "step2_text": copy_info["step2_text"],
                    "step3_text": copy_info["step3_text"],
                }

                if bucket == "unread_sent_candidate":
                    dialog_id = int(primary_dlg["id"]) if primary_dlg is not None else None
                    acc_id = (
                        safe_int(primary_dlg.get("account_id"))
                        if primary_dlg is not None
                        else (
                            safe_int(rec.get("sent_account_id"))
                            or safe_int(rec.get("assigned_account_id"))
                        )
                    )
                    acc_row = accounts_by_id.get(acc_id) if acc_id is not None else None
                    read_outbox_max = (
                        int(primary_dlg.get("read_outbox_max_id") or 0)
                        if primary_dlg is not None
                        else 0
                    )
                    active_out_ids = (
                        list(primary_dlg["msg_summary"]["active_out_tg_ids"])
                        if primary_dlg is not None
                        else []
                    )
                    msg_ids = sorted(
                        mid for mid in active_out_ids if mid > read_outbox_max
                    )
                    acc_connected = bool(
                        acc_row is not None
                        and str(acc_row.get("status") or "").strip().lower() == "connected"
                        and str(acc_row.get("health") or "").strip().lower() == "active"
                    )
                    revoke_eligible = bool(
                        dialog_id is not None and msg_ids and acc_connected
                    )
                    missing_sync_history = bool(
                        acc_connected and (dialog_id is None or not msg_ids)
                    )
                    enqueue_allowed = not missing_sync_history
                    enqueue_block_reason = (
                        "skipped_unread_missing_msg_ids"
                        if missing_sync_history
                        else None
                    )
                    if revoke_eligible:
                        reengage_policy = "revoke_then_reenroll"
                    elif missing_sync_history:
                        reengage_policy = "blocked_live_account_missing_msg_ids"
                    else:
                        reengage_policy = "unrevokable_dead_or_deleted_account"
                    entry.update(
                        {
                            "dialog_id": dialog_id,
                            "account_id": acc_id,
                            "acc_connected": acc_connected,
                            "msg_ids": msg_ids,
                            "revoke_eligible": revoke_eligible,
                            "enqueue": enqueue_allowed,
                            "enqueue_block_reason": enqueue_block_reason,
                            "reengage_policy": reengage_policy,
                        }
                    )
                    camp_stat["qualified_unread"] += 1
                else:
                    err_text = _clean_field(rec.get("error_text"))
                    retry_strategy = (
                        "non_ru_active_or_wa"
                        if (err_text and _REGIONAL_BLOCK_ERR_RE.search(err_text))
                        else "standard_tg_or_wa"
                    )
                    entry.update(
                        {
                            "error_text": err_text or None,
                            "retry_strategy": retry_strategy,
                            "wa_url": _build_wa_url(clean_phone),
                            "enqueue": True,
                            "enqueue_block_reason": None,
                        }
                    )
                    camp_stat["qualified_never_sent"] += 1

                raw_qualified_candidates.append(entry)

            camp_stat["buckets"] = dict(camp_buckets)
            per_campaign_stats[str(cid)] = camp_stat

        # Enforce cross-campaign protection for identities already replied/read elsewhere
        qualified_unread_to_revoke: list[dict[str, Any]] = []
        qualified_never_sent: list[dict[str, Any]] = []
        for item in raw_qualified_candidates:
            uname, lid, tg_uid, ph = _identity_keys(
                username=item.get("username"),
                lead_id=item.get("lead_id"),
                telegram_user_id=item.get("telegram_user_id"),
                phone=item.get("phone"),
            )
            is_protected_elsewhere = bool(
                (uname and uname in protected_unames)
                or (lid is not None and lid in protected_lead_ids)
                or (tg_uid is not None and tg_uid in protected_tg_uids)
                or (ph and ph in protected_phones)
            )
            if is_protected_elsewhere:
                rejection_reasons["rejected_cross_campaign_replied_or_read"] += 1
                cstat = per_campaign_stats[str(item["campaign_id"])]
                if item["bucket"] == "unread_sent_candidate":
                    cstat["qualified_unread"] = max(0, cstat["qualified_unread"] - 1)
                else:
                    cstat["qualified_never_sent"] = max(
                        0, cstat["qualified_never_sent"] - 1
                    )
                continue
            if item["bucket"] == "unread_sent_candidate":
                qualified_unread_to_revoke.append(item)
            else:
                qualified_never_sent.append(item)

        all_qualified = qualified_unread_to_revoke + qualified_never_sent
        breakdown = {
            "total": len(all_qualified),
            "en": sum(1 for x in all_qualified if x["language"] == "en"),
            "ru": sum(1 for x in all_qualified if x["language"] == "ru"),
            "agency": sum(1 for x in all_qualified if x["buyer_type"] == "agency"),
            "agency_en": sum(
                1
                for x in all_qualified
                if x["buyer_type"] == "agency" and x["language"] == "en"
            ),
            "agency_ru": sum(
                1
                for x in all_qualified
                if x["buyer_type"] == "agency" and x["language"] == "ru"
            ),
            "tier1_whale": sum(1 for x in all_qualified if x["tier"] == "tier1_whale"),
            "tier2_mass": sum(1 for x in all_qualified if x["tier"] == "tier2_mass"),
            "unread_to_revoke": len(qualified_unread_to_revoke),
            "revoke_eligible": sum(
                1 for x in qualified_unread_to_revoke if x["revoke_eligible"]
            ),
            "unread_missing_msg_ids": sum(
                1
                for x in qualified_unread_to_revoke
                if x.get("enqueue_block_reason") == "skipped_unread_missing_msg_ids"
            ),
            "enqueueable": sum(1 for x in all_qualified if x.get("enqueue", True)),
            "never_sent": len(qualified_never_sent),
            "has_wa_fallback": sum(
                1 for x in qualified_never_sent if x.get("wa_url")
            ),
        }

        preview_candidates = [x for x in all_qualified if x.get("enqueue", True)] or all_qualified
        preview_samples = _select_preview_samples(preview_candidates, limit=preview_limit)

        apply_results: dict[str, Any] = {
            "applied": False,
            "revoke_log": [],
            "revoked_count": 0,
            "stopped_on_rate_limit": False,
            "stop_reason": None,
            "campaigns": {},
            "inserted_en": 0,
            "inserted_ru": 0,
            "skipped_duplicates": 0,
            "skipped_unrevoked": 0,
            "skipped_unread_missing_msg_ids": 0,
            "skipped_phone_only_wa_fallback": 0,
        }

        if apply:
            revoke_log: list[dict[str, Any]] = []
            revoked_recipient_ids: set[int] = set()
            unrevoked_recipient_ids: set[int] = set()
            stopped_on_rate_limit = False
            stop_reason: str | None = None

            existing_target_u: set[str] = set()
            existing_target_l: set[int] = set()
            existing_target_t: set[int] = set()
            existing_target_p: set[str] = set()
            for tname in (TARGET_CAMPAIGN_EN, TARGET_CAMPAIGN_RU):
                trow = conn.execute(
                    "SELECT id FROM campaigns WHERE name = ? ORDER BY id ASC LIMIT 1",
                    (tname,),
                ).fetchone()
                if trow is not None:
                    su, sl, st, sp = _load_existing_campaign_identities(
                        conn, int(trow["id"])
                    )
                    existing_target_u.update(su)
                    existing_target_l.update(sl)
                    existing_target_t.update(st)
                    existing_target_p.update(sp)

            def _already_in_target(item_obj: Mapping[str, Any]) -> bool:
                u, l_id, t_id, p_val = _identity_keys(
                    username=item_obj.get("username"),
                    lead_id=item_obj.get("lead_id"),
                    telegram_user_id=item_obj.get("telegram_user_id"),
                    phone=item_obj.get("phone"),
                )
                return bool(
                    (u and u in existing_target_u)
                    or (l_id is not None and l_id in existing_target_l)
                    or (t_id is not None and t_id in existing_target_t)
                    or (p_val and p_val in existing_target_p)
                )

            eligible_revokes = [
                item
                for item in qualified_unread_to_revoke
                if item["revoke_eligible"] and not _already_in_target(item)
            ]
            if eligible_revokes and http_client is None:
                logger.warning(
                    "--apply without --base-url: skipping HTTP DELETE for %d revoke-eligible recipients",
                    len(eligible_revokes),
                )
                for item in eligible_revokes:
                    unrevoked_recipient_ids.add(int(item["recipient_id"]))
            elif eligible_revokes and http_client is not None:
                total_msgs = sum(len(item["msg_ids"]) for item in eligible_revokes)
                msg_counter = 0
                for item in eligible_revokes:
                    rid = int(item["recipient_id"])
                    dlg_id = int(item["dialog_id"])
                    acc_id = item.get("account_id")
                    if stopped_on_rate_limit:
                        unrevoked_recipient_ids.add(rid)
                        continue
                    item_ok = True
                    for mid in item["msg_ids"]:
                        msg_counter += 1
                        res = http_client.delete_dialog_message(dlg_id, int(mid))
                        log_entry = {
                            "recipient_id": rid,
                            "campaign_id": int(item["campaign_id"]),
                            "dialog_id": dlg_id,
                            "account_id": acc_id,
                            "msg_id": int(mid),
                            "status_code": res["status_code"],
                            "ok": res["ok"] or res["already_missing"],
                            "rate_limited": res["rate_limited"],
                            "detail": res["detail"],
                        }
                        revoke_log.append(log_entry)
                        if res["rate_limited"]:
                            stopped_on_rate_limit = True
                            stop_reason = (
                                f"HTTP {res['status_code']} on dialog={dlg_id} msg={mid}: {res['detail']}"
                            )
                            logger.warning("Revoke stopped due to rate limit: %s", stop_reason)
                            item_ok = False
                            break
                        if res["ok"]:
                            apply_results["revoked_count"] += 1
                        elif not res["already_missing"]:
                            item_ok = False
                            logger.warning(
                                "Revoke failed dialog=%s msg=%s status=%s detail=%s",
                                dlg_id,
                                mid,
                                res["status_code"],
                                res["detail"],
                            )
                        if float(delete_delay) > 0 and msg_counter < total_msgs:
                            time.sleep(float(delete_delay))
                    if item_ok:
                        revoked_recipient_ids.add(rid)
                    else:
                        unrevoked_recipient_ids.add(rid)

            apply_results["applied"] = True
            apply_results["revoke_log"] = revoke_log
            apply_results["stopped_on_rate_limit"] = stopped_on_rate_limit
            apply_results["stop_reason"] = stop_reason

            # Decide which qualified recipients can safely be enrolled into paused campaigns
            enroll_by_lang: dict[str, list[dict[str, Any]]] = {"en": [], "ru": []}
            for item in all_qualified:
                rid = int(item["recipient_id"])
                if item.get("enqueue") is False:
                    if item.get("enqueue_block_reason") == "skipped_unread_missing_msg_ids":
                        apply_results["skipped_unread_missing_msg_ids"] += 1
                    continue
                if item["bucket"] == "unread_sent_candidate" and item["revoke_eligible"]:
                    if rid in unrevoked_recipient_ids:
                        apply_results["skipped_unrevoked"] += 1
                        continue
                has_tg_target = bool(
                    item.get("username") or (item.get("telegram_user_id") is not None)
                )
                if not has_tg_target:
                    apply_results["skipped_phone_only_wa_fallback"] += 1
                    continue
                lang_key = "ru" if item["language"] == "ru" else "en"
                enroll_by_lang[lang_key].append(item)

            with locked_conn(conn):
                now_ts = utc_now()
                target_specs = (
                    ("en", TARGET_CAMPAIGN_EN, "whale_mass"),
                    ("ru", TARGET_CAMPAIGN_RU, "whale_mass_ru"),
                )
                for lang_key, camp_name, camp_prof in target_specs:
                    batch = enroll_by_lang[lang_key]
                    if not batch:
                        continue
                    target_cid = _ensure_reengage_campaign(
                        conn, name=camp_name, language=lang_key, copy_profile=camp_prof
                    )
                    apply_results["campaigns"][lang_key] = {
                        "campaign_id": target_cid,
                        "name": camp_name,
                        "status": "paused",
                    }
                    seen_u, seen_l, seen_t, seen_p = _load_existing_campaign_identities(
                        conn, target_cid
                    )
                    inserted_cnt = 0
                    for item in batch:
                        uname, lid, tg_uid, ph = _identity_keys(
                            username=item.get("username"),
                            lead_id=item.get("lead_id"),
                            telegram_user_id=item.get("telegram_user_id"),
                            phone=item.get("phone"),
                        )
                        if (
                            (uname and uname in seen_u)
                            or (lid is not None and lid in seen_l)
                            or (tg_uid is not None and tg_uid in seen_t)
                            or (ph and ph in seen_p)
                        ):
                            apply_results["skipped_duplicates"] += 1
                            continue

                        extra_meta = {
                            "reengaged_from_campaign_id": int(item["campaign_id"]),
                            "reengaged_from_recipient_id": int(item["recipient_id"]),
                            "reengage_bucket": item["bucket"],
                            "buyer_type": item["buyer_type"],
                            "tier": item["tier"],
                            "copy_profile": item["copy_profile"],
                        }
                        if item.get("wa_url"):
                            extra_meta["wa_url"] = item["wa_url"]
                        if item.get("retry_strategy"):
                            extra_meta["retry_strategy"] = item["retry_strategy"]

                        conn.execute(
                            """
                            INSERT INTO campaign_recipients (
                                campaign_id, lead_id, assigned_account_id, sent_account_id,
                                telegram_user_id, username, name, phone, company, note,
                                website, category, their_angle, our_angle, hook,
                                step1_text, step2_text, step3_text, extra_json,
                                current_step, status, last_sent_at, error_text,
                                created_at, updated_at
                            ) VALUES (
                                ?, ?, NULL, NULL,
                                ?, ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?,
                                ?, ?, ?, ?,
                                0, 'pending', NULL, NULL,
                                ?, ?
                            )
                            """,
                            (
                                target_cid,
                                lid,
                                tg_uid,
                                uname or None,
                                (item.get("name") or item.get("company") or uname or None),
                                ph or None,
                                item.get("company") or None,
                                item.get("note") or None,
                                item.get("website") or None,
                                item.get("category") or None,
                                item.get("their_angle") or None,
                                item.get("our_angle") or None,
                                item.get("hook") or None,
                                item["step1_text"],
                                item["step2_text"] or None,
                                item["step3_text"] or None,
                                json.dumps(extra_meta, ensure_ascii=False),
                                now_ts,
                                now_ts,
                            ),
                        )
                        if uname:
                            seen_u.add(uname)
                        if lid is not None:
                            seen_l.add(lid)
                        if tg_uid is not None:
                            seen_t.add(tg_uid)
                        if ph:
                            seen_p.add(ph)
                        inserted_cnt += 1
                    if lang_key == "en":
                        apply_results["inserted_en"] = inserted_cnt
                    else:
                        apply_results["inserted_ru"] = inserted_cnt
                conn.commit()
    finally:
        conn.close()

    report: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run",
        "generated_at": utc_now(),
        "db_path": str(eff_db_path),
        "campaign_ids_requested": list(target_cids),
        "missing_campaign_ids": missing_cids,
        "skipped_ofm_campaigns": skipped_ofm,
        "inbox_sync": inbox_sync_result,
        "per_campaign_stats": per_campaign_stats,
        "bucket_totals": dict(bucket_totals),
        "rejection_reasons": dict(rejection_reasons.most_common()),
        "qualified_breakdown": breakdown,
        "qualified_unread_to_revoke": qualified_unread_to_revoke,
        "qualified_never_sent": qualified_never_sent,
        "preview_samples": preview_samples,
        "apply_results": apply_results,
    }

    if report_out:
        out_path = Path(report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    return report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Classify, re-filter, and safely re-engage old non-OFM CRM outreach campaigns."
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"Path to crm.db (default: {DEFAULT_DB})",
    )
    parser.add_argument(
        "--campaign-ids",
        default="5,22,23",
        help="Comma-separated source campaign IDs (default: 5,22,23)",
    )
    parser.add_argument(
        "--sync-inbox",
        action="store_true",
        help="Call POST /api/inbox/sync via --base-url before classifying",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("CRMTG_BASE_URL", ""),
        help="CRM HTTP base URL (e.g. http://127.0.0.1:18084)",
    )
    parser.add_argument(
        "--username",
        default=os.environ.get("CRM_ADMIN_USERNAME", "tim"),
        help="CRM username for POST /api/auth/login",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("CRM_ADMIN_PASSWORD", ""),
        help="CRM password for POST /api/auth/login",
    )
    parser.add_argument(
        "--api-token",
        default=os.environ.get("MCP_API_KEY", ""),
        help="Optional Bearer/MCP API key",
    )
    parser.add_argument(
        "--sync-account-id",
        type=int,
        default=None,
        help="Optional account_id passed to POST /api/inbox/sync",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze only: 0 DB writes, 0 HTTP DELETEs (default)",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Revoke eligible unread messages via HTTP DELETE and populate paused EN/RU campaigns",
    )
    parser.add_argument(
        "--delete-delay",
        type=float,
        default=0.5,
        help="Delay in seconds between HTTP DELETE revoke calls (default: 0.5)",
    )
    parser.add_argument(
        "--report-out",
        default=str(DEFAULT_REPORT_PATH),
        help=f"Output JSON report path (default: {DEFAULT_REPORT_PATH})",
    )
    parser.add_argument(
        "--preview-limit",
        type=int,
        default=10,
        help="Number of generated Step 1 preview samples in report (default: 10)",
    )
    parser.add_argument(
        "--strict-site-only",
        action="store_true",
        help="Require strict site/role match without structured База Все2 no-site business fit",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _build_arg_parser().parse_args(argv)
    report = run_reengage_old_base(
        db_path=args.db,
        campaign_ids=args.campaign_ids,
        sync_inbox=bool(args.sync_inbox),
        base_url=args.base_url,
        username=args.username,
        password=args.password,
        api_token=args.api_token,
        sync_account_id=args.sync_account_id,
        apply=bool(args.apply),
        delete_delay=float(args.delete_delay),
        report_out=args.report_out,
        preview_limit=int(args.preview_limit),
        allow_no_site=not bool(args.strict_site_only),
    )
    summary = {
        "mode": report["mode"],
        "skipped_ofm_campaigns": report["skipped_ofm_campaigns"],
        "bucket_totals": report["bucket_totals"],
        "qualified_breakdown": report["qualified_breakdown"],
        "rejection_reasons": report["rejection_reasons"],
        "preview_count": len(report["preview_samples"]),
        "apply_results": {
            k: v
            for k, v in report["apply_results"].items()
            if k != "revoke_log"
        },
        "report_out": str(args.report_out),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
