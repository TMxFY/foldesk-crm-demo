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
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
from html.parser import HTMLParser
import inspect
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlparse

import requests

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from app.db import DEFAULT_DB, as_dict, connect, locked_conn, safe_int, utc_now
from app.hygiene import is_ofm_campaign_name

try:
    from leadgen.greeting_names import (
        has_all_caps_greeting_name,
        has_latin_name_in_ru_greeting,
        has_natural_greeting,
        has_non_person_greeting_name,
        resolve_greeting_first_name,
        validate_greeting,
    )
    from leadgen.language_router import detect_lead_language
    from leadgen.outreach_copy import (
        _LEGACY_BRAND_RE,
        _looks_like_person_only,
        build_outreach_sequence,
        check_copy_language,
        sanitize_copy_text,
    )
    from leadgen.relay_route import chat_with_model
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
        LINK_RE,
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
    from leadgen.tg_web_client import probe_tme_handle_web
except ImportError:
    from greeting_names import (
        has_all_caps_greeting_name,
        has_latin_name_in_ru_greeting,
        has_natural_greeting,
        has_non_person_greeting_name,
        resolve_greeting_first_name,
        validate_greeting,
    )
    from language_router import detect_lead_language
    from outreach_copy import (
        _LEGACY_BRAND_RE,
        _looks_like_person_only,
        build_outreach_sequence,
        check_copy_language,
        sanitize_copy_text,
    )
    from relay_route import chat_with_model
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
        LINK_RE,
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
    from tg_web_client import probe_tme_handle_web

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

ANTI_NOISE_REASONS: tuple[str, ...] = (
    "empty_no_product_context",
    "github_pet_project",
    "non_decision_maker",
    "hardware_infra_b2b",
    "invalid_tg_username",
    "wa_only_skipped_tg",
)

_VALID_TG_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_TG_HANDLE_URL_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/([A-Za-z0-9_]+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_TG_RESERVED_URL_PATHS = frozenset({"s", "joinchat", "addstickers", "proxy", "iv", "share", "bg"})
_USERNAME_STUBS = frozenset(
    {
        "linkedin",
        "telegram",
        "whatsapp",
        "instagram",
        "twitter",
        "facebook",
        "youtube",
        "tiktok",
        "github",
        "gitlab",
        "discord",
        "slack",
        "email",
        "none",
        "null",
        "na",
        "n/a",
        "nan",
        "nil",
        "void",
        "empty",
        "unknown",
        "undefined",
        "anonymous",
        "anon",
        "confidential",
        "test",
        "testing",
        "demo",
        "sample",
        "example",
        "admin",
        "administrator",
        "support",
        "help",
        "info",
        "contact",
        "sales",
        "user",
        "username",
        "handle",
        "tg",
        "tme",
        "link",
        "url",
        "website",
        "http",
        "https",
        "www",
        "bot",
        "channel",
        "group",
        "placeholder",
        "stub",
        "default",
        "n_a",
        "not_set",
        "no_username",
        "not_available",
        "phone",
    }
)

_REPO_HOSTS = frozenset({"github.com", "gitlab.com", "gist.github.com"})
_ALNUM_RE = re.compile(r"[A-Za-z0-9А-Яа-яЁё]")
_CYRILLIC_CHAR_RE = re.compile(r"[А-Яа-яЁё]")
_LETTER_CHAR_RE = re.compile(r"[A-Za-zА-Яа-яЁё]")
_RU_DOMAIN_SUFFIXES = (".ru", ".su", ".рф", ".by", ".kz", ".xn--p1ai")

_GENERIC_RU_CRM_NOTE_RE = re.compile(
    r"(?:уточнить|не\s+указан\w*|нет\s+инф\w*|нет\s+описани\w*|без\s+описани\w*|"
    r"без\s+сайта|неизвестн\w*|проверить|потенциальн\w*|релевантн\w*|подходит|"
    r"сделать\s+оффер|предложить|написать\s+в|лид\s+из|парсинг|контакт\s+из|"
    r"нужен\s+трафик|нуждается\s+в\s+трафике|нужно\s+привлечение|возможно\s+.{0,25}проект|"
    r"чем\s+занимается|без\s+продукта|детали\s+продукта|описание\s+отсутствует|пустой\s+профиль)",
    re.IGNORECASE,
)
_CONCRETE_PRODUCT_NOUN_RE = re.compile(
    r"(?:\b(?:saas|e-?com\w*|d2c|dtc|exchange|wallet|defi|web3|igaming|edtech|fintech|agenc\w*)\b|"
    r"агентств\w*|студи[яи]|бирж\w*|платформ\w*|сервис\w*|приложени\w*|магазин\w*|бренд\w*|маркетплейс\w*|клуб\w*)",
    re.IGNORECASE,
)

_HIRING_ROLE_PHRASE_RE = re.compile(
    r"\b(?:hiring|looking\s+for|seeking|need|recruiting|ищем|ищу|нужен|нужна|нужны|требуется|требуются)\s+"
    r"(?:a\s+|an\s+|senior\s+|middle\s+|junior\s+|lead\s+)?"
    r"(?:[a-zа-яё\-/]+\s+){0,2}"
    r"(?:pm|prodlead|product\s+managers?|project\s+managers?|full[\s-]*stack(?:\s+(?:developers?|dev|engineers?))?|fullstack|"
    r"backend\s+(?:developers?|dev|engineers?)|frontend\s+(?:developers?|dev|engineers?)|software\s+engineers?|"
    r"developers?|programmers?|engineers?|designers?|qa\s+engineers?|analysts?|interns?|trainees?|"
    r"разработчик\w*|программист\w*|дизайнер\w*|аналитик\w*|стаж[её]р\w*|тестировщик\w*)\b"
    r"(?!\s+(?:job|work|role|position|internship|gig)\b)",
    re.IGNORECASE,
)
_NON_DECISION_MAKER_RE = re.compile(
    r"(?:"
    r"(?<!dm/)(?<!/)(?<!\d\s)(?<!\d)(?<!to\s)(?<!in\s)(?<!via\s)\bpm\b"
    r"(?!\s+(?:me|for|open|to|if|us|please|pls|anytime)\b)(?!/)(?!\.me\b)"
    r"|\b(?:product\s+manager|project\s+manager|prod\s*lead|prodlead|"
    r"full[\s-]*stack(?:\s+(?:developer|dev|engineer))?|backend\s+(?:developer|dev|engineer)|"
    r"frontend\s+(?:developer|dev|engineer)|software\s+engineer|developer|programmer|"
    r"designer|qa\s+engineer|analyst|intern|trainee)\b|"
    r"\b(?:разработчик(?:ом)?|программист(?:ом|ка)?|дизайнер(?:ом|ка)?|"
    r"аналитик(?:ом)?|стаж[её]р(?:ом|ка)?|тестировщик(?:ом|ца)?)\b|"
    r"\b(?:бизнес|системн\w+|продуктов\w+|финансов\w+|маркетингов\w+)[\s-]+аналитик\w*\b|"
    r"\bаналитик\w*\s+данных\b)",
    re.IGNORECASE,
)
_LPR_MARKER_BASE_RE = re.compile(
    r"(?:\b(?:founder|co[\s-]?founder|cofounder|ceo|cmo|cto|coo|owner|partner|head|director|vp|chief)\b|"
    r"\b(?:основател\w*|соосновател\w*|фаундер\w*|владел\w*|директор\w*|руководител\w*|партн[её]р\w*|хэд\w*)\b)",
    re.IGNORECASE,
)
_LPR_LIID_CONTEXT_RE = re.compile(
    r"(?:\b(?:тим[\s-]?лид\w*|продакт[\s-]?лид\w*|тех[\s-]?лид\w*|маркетинг[\s-]?лид\w*)\b|"
    r"(?<![а-яё])лид(?:\s+(?:маркетинг\w*|продукт\w*|команд\w*|рост\w*|направлени\w*|growth|product))?\b)",
    re.IGNORECASE,
)

_HARDWARE_INFRA_B2B_RE = re.compile(
    r"(?:\b(?:hardware|robotics|robot|industrial\s+automation|factory\s+automation|"
    r"ota\s+firmware|firmware|embedded(?:\s+(?:system|systems|software|linux|engineer|dev))?|"
    r"plc|scada|iot\s+hardware|iiot|pcb|semiconductor|microcontroller|sensor\s+network|"
    r"cnc|drone\s+hardware|industrial\s+iot|manufacturing\s+automation)\b|"
    r"\b(?:робототехник\w*|промышленн\w*\s+автоматизац\w*|прошивк\w*|встраиваем\w*\s+систем\w*|"
    r"аппаратн\w*\s+обеспечени\w*|плк|асу\s*тп|микроконтроллер\w*|мехатроник\w*)\b)",
    re.IGNORECASE,
)
_HARDWARE_CONSUMER_SAAS_GROWTH_RE = re.compile(
    r"(?:\b(?:b2c|consumer[\s-]+(?:app|brand|product|electronics)|mobile\s+app|ios\s+app|android\s+app|"
    r"app\s+store|google\s+play|subscription\s+app|saas|b2b\s+saas|ai\s+app|ai\s+saas|"
    r"ecom|e-com|ecommerce|e-commerce|d2c|dtc|shopify|wildberries|ozon|online\s+store|hardware\s+wallet|"
    r"ugc|reels|tiktok|instagram|short[\s-]*form|paid\s+social|media\s*buy\w*|mediabuy\w*|"
    r"performance\s+marketing|growth\s+marketing|user\s+acquisition|digital\s+marketing|"
    r"marketing\s+agenc\w*)\b|"
    r"\b(?:потребительск\w*\s+приложени\w*|интернет[\s-]+магазин\w*|маркетплейс\w*|селле[рр]\w*|"
    r"маркетингов\w*\s+агентств\w*|рекламн\w*\s+агентств\w*|трафик\w*|креатив\w*)\b)",
    re.IGNORECASE,
)

_PARKED_OR_FOR_SALE_SITE_RE = re.compile(
    r"(?:domain\s+(?:is\s+)?for\s+sale|buy\s+this\s+domain|inquire\s+about\s+this\s+domain|"
    r"make\s+an\s+offer\s+on\s+this\s+domain|domain\s+(?:is\s+)?parked|parked\s+free|"
    r"parkingcrew|sedoparking|hugedomains|afternic|dan\.com|domain\s+has\s+expired|"
    r"account\s+suspended|домен\s+прода[её]тся|купить\s+этот\s+домен|"
    r"срок\s+регистрации\s+домена\s+ист[её]к)",
    re.IGNORECASE,
)


def _load_dotenv_if_needed(env_path: Path | None = None) -> None:
    if (os.getenv("CRMTG_E2E_SANDBOX") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    if (os.getenv("CRMTG_SKIP_DOTENV") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    target = env_path or (WORKTREE_ROOT / ".env")
    if not target.is_file():
        return
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        logger.debug("Could not read dotenv %s: %s", target, exc)
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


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


def _parse_tg_username(raw: Any) -> tuple[str, bool]:
    """Return `(valid_normalized_username, raw_was_nonempty_input)`."""
    raw_txt = _fix_mojibake(raw).strip()
    if not raw_txt or raw_txt == "-":
        return "", False
    cand = raw_txt.lstrip("@").strip()
    url_m = _TG_HANDLE_URL_RE.match(cand)
    if url_m:
        extracted = url_m.group(1).strip()
        if extracted.casefold() in _TG_RESERVED_URL_PATHS:
            return "", True
        cand = extracted
    if not cand or cand.casefold() in _USERNAME_STUBS:
        return "", True
    if not _VALID_TG_USERNAME_RE.fullmatch(cand):
        return "", True
    return cand, True


def _normalize_username(raw: Any) -> str:
    valid, _ = _parse_tg_username(raw)
    return valid


def _has_invalid_raw_username(rec: Mapping[str, Any]) -> bool:
    valid, raw_provided = _parse_tg_username(rec.get("username"))
    return raw_provided and not valid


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


def _normalize_greeting_first_name(raw_name: str, language: str = "en") -> str:
    """Extract and normalize a clean first name token for Telegram greetings."""
    cleaned = strip_broken_placeholders(raw_name)
    if not cleaned:
        return ""
    return resolve_greeting_first_name(cleaned, language)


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


def _extract_extra_dict(rec: Mapping[str, Any]) -> dict[str, Any]:
    raw_extra = rec.get("extra_json")
    if isinstance(raw_extra, Mapping):
        return dict(raw_extra)
    if isinstance(raw_extra, str) and raw_extra.strip():
        try:
            parsed = json.loads(raw_extra)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except (ValueError, TypeError) as exc:
            logger.debug("Invalid extra_json ignored: %s", exc)
    return {}


def _rec_field(rec: Mapping[str, Any], *keys: str) -> str:
    extra: dict[str, Any] | None = None
    for key in keys:
        val = rec.get(key)
        if val is not None and str(val).strip():
            return _clean_field(val)
    if "extra_json" in rec:
        extra = _extract_extra_dict(rec)
        for key in keys:
            val = extra.get(key)
            if val is not None and str(val).strip():
                return _clean_field(val)
    return ""


def _effective_bio(rec: Mapping[str, Any]) -> str:
    if "live_tg_bio" in rec:
        return strip_broken_placeholders(rec.get("live_tg_bio"))
    return strip_broken_placeholders(_rec_field(rec, "bio"))


def _effective_product_desc(rec: Mapping[str, Any]) -> str:
    return strip_broken_placeholders(
        _rec_field(rec, "product_desc", "what_they_do", "description", "lead_description")
    )


def _alnum_count(text: str) -> int:
    return len(_ALNUM_RE.findall(text or ""))


def _is_generic_ru_crm_note(text: str) -> bool:
    cleaned = strip_broken_placeholders(text)
    if not cleaned:
        return True
    if _GENERIC_RU_CRM_NOTE_RE.search(cleaned):
        return True
    if _CYRILLIC_CHAR_RE.search(cleaned) and not _CONCRETE_PRODUCT_NOUN_RE.search(cleaned):
        return True
    return False


def _extract_all_links(text: str) -> list[str]:
    if not text:
        return []
    links = [raw.rstrip(".,;:!?)\"'>]") for raw in LINK_RE.findall(text)]
    for tok in re.split(r"[\s,;]+", text):
        cand = tok.strip().rstrip(".,;:!?)\"'>]")
        if not cand or "@" in cand:
            continue
        low = cand.lower()
        if any(host in low for host in _REPO_HOSTS):
            if cand not in links:
                links.append(cand)
    return links


def _extract_url_host(raw_url: str) -> str:
    s = (raw_url or "").strip().strip("<>\"'()")
    if not s or s.startswith("@"):
        return ""
    if "://" not in s:
        s = f"https://{s}"
    try:
        host = (urlparse(s).hostname or "").lower().removeprefix("www.").rstrip(".")
    except ValueError:
        return ""
    return host


def _has_repo_pet_link(text: str) -> bool:
    for link in _extract_all_links(text):
        host = _extract_url_host(link)
        if host in _REPO_HOSTS or host.endswith(".gitlab.com"):
            return True
    return False


def _has_ru_domain(values: Sequence[str]) -> bool:
    for val in values:
        for tok in re.split(r"[\s,;]+", val or ""):
            if not tok or "@" in tok and "://" not in tok:
                continue
            host = _extract_url_host(tok)
            if not host:
                continue
            candidates = [host]
            try:
                candidates.append(host.encode("ascii").decode("idna").casefold())
            except UnicodeError as exc:
                logger.debug("IDNA host decode skipped for %s: %s", host, exc)
            if any(cand.endswith(_RU_DOMAIN_SUFFIXES) for cand in candidates):
                return True
    return False


def _has_lpr_marker(text: str, *, allow_bare_ru_liid: bool) -> bool:
    if not text:
        return False
    if _LPR_MARKER_BASE_RE.search(text):
        return True
    if allow_bare_ru_liid:
        return bool(_LPR_LIID_CONTEXT_RE.search(text))
    return bool(
        re.search(
            r"(?:\b(?:тим[\s-]?лид\w*|продакт[\s-]?лид\w*|тех[\s-]?лид\w*|маркетинг[\s-]?лид\w*)\b|"
            r"\bлид\s+(?:маркетинг\w*|продукт\w*|команд\w*|рост\w*|направлени\w*|growth|product)\b)",
            text,
            re.IGNORECASE,
        )
    )


def _is_non_decision_maker_text(
    primary_role_bio_text: str,
    secondary_text: str = "",
) -> bool:
    primary_clean = (primary_role_bio_text or "").strip()
    secondary_clean = (secondary_text or "").strip()
    combined = f"{primary_clean}\n{secondary_clean}".strip()
    if not combined:
        return False
    cleaned_combined = _HIRING_ROLE_PHRASE_RE.sub(" ", combined)
    if not _NON_DECISION_MAKER_RE.search(cleaned_combined):
        return False
    has_lpr_primary = _has_lpr_marker(primary_clean, allow_bare_ru_liid=True)
    has_lpr_secondary = _has_lpr_marker(secondary_clean, allow_bare_ru_liid=False)
    return not (has_lpr_primary or has_lpr_secondary)


def check_strict_anti_noise_rules(
    rec: Mapping[str, Any],
    *,
    live_only_bio: str = "",
    live_only_name: str = "",
    check_username: bool = True,
) -> str | None:
    """Apply the 5 strict anti-noise rules; returns rule name or None."""
    if check_username and _has_invalid_raw_username(rec):
        return "invalid_tg_username"

    company = strip_broken_placeholders(rec.get("company"))
    valid_company = (
        company
        if (company and not is_invalid_product_name(company) and not _looks_like_any_person_name(company))
        else ""
    )
    bio = strip_broken_placeholders(live_only_bio) if live_only_bio else _effective_bio(rec)
    tg_name = strip_broken_placeholders(live_only_name or _rec_field(rec, "live_tg_name", "name"))
    role_field = strip_broken_placeholders(_rec_field(rec, "role", "title"))
    product_desc = _effective_product_desc(rec)
    their_angle = strip_broken_placeholders(rec.get("their_angle"))
    note = strip_broken_placeholders(rec.get("note") or rec.get("lead_note"))
    category = strip_broken_placeholders(rec.get("category") or rec.get("lead_niche"))
    site_title = strip_broken_placeholders(rec.get("live_site_title"))
    site_desc = strip_broken_placeholders(rec.get("live_site_description"))
    website = _clean_field(rec.get("website") or rec.get("lead_url") or rec.get("url") or rec.get("project_url") or rec.get("site"))

    link_sources = "\n".join(
        part
        for part in (website, bio, product_desc, their_angle, note)
        if part
    )
    commercial_links = extract_product_links(link_sources)
    if _has_repo_pet_link(link_sources) and not commercial_links:
        return "github_pet_project"

    has_valid_commercial_site = bool(commercial_links)
    is_dead_rescued_high = (
        str(rec.get("live_site_status") or "").strip().lower() == "dead_rescued"
        and str(_rec_field(rec, "intent_priority") or "").strip().lower() == "high"
        and bool(extract_product_links(_clean_field(rec.get("dead_website"))))
    )
    meaningful_primary_len = _alnum_count(" ".join(p for p in (valid_company, bio, product_desc) if p))
    if not has_valid_commercial_site and not is_dead_rescued_high and meaningful_primary_len < 15:
        has_concrete_fallback = False
        if valid_company and their_angle and not _is_generic_ru_crm_note(their_angle):
            angle_alnum = _alnum_count(their_angle)
            if angle_alnum >= 15 and (meaningful_primary_len + angle_alnum) >= 20:
                has_concrete_fallback = True
        if not has_concrete_fallback:
            return "empty_no_product_context"

    primary_lpr_text = "\n".join(
        p for p in (role_field, tg_name, bio) if p
    )
    secondary_lpr_text = "\n".join(
        p for p in (product_desc, their_angle) if p
    )
    if _is_non_decision_maker_text(primary_lpr_text, secondary_lpr_text):
        return "non_decision_maker"

    hardware_text = "\n".join(
        p
        for p in (valid_company or company, bio, product_desc, site_title, site_desc, their_angle, category, note)
        if p
    )
    if _HARDWARE_INFRA_B2B_RE.search(hardware_text) and not _HARDWARE_CONSUMER_SAAS_GROWTH_RE.search(hardware_text):
        return "hardware_infra_b2b"

    return None


def build_profile_blob(rec: Mapping[str, Any]) -> str:
    """Concatenate canonical recipient + lead profile fields for ICP filtering."""
    parts: list[str] = []
    for key in (
        "name",
        "live_tg_name",
        "company",
        "website",
        "live_site_title",
        "live_site_description",
        "bio",
        "live_tg_bio",
        "product_desc",
        "what_they_do",
        "category",
        "their_angle",
        "note",
        "lead_niche",
        "lead_url",
        "lead_note",
        "lead_description",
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
    """Run calibrated tg_scrape_posters filter (NO typesafe_leads), 5 anti-noise rules, and CRM fit."""
    profile_blob = build_profile_blob(rec)
    role_probe_blob = _HIRING_ROLE_PHRASE_RE.sub(" ", profile_blob)
    role = categorize(role_probe_blob)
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

    if _has_invalid_raw_username(rec):
        return False, "rejected_anti_noise:invalid_tg_username", meta_base

    if uname and uname.endswith("bot"):
        return False, "rejected_non_icp:bot_username", meta_base

    if not profile_blob:
        return False, "rejected_anti_noise:empty_no_product_context", meta_base

    if is_spam_shill(profile_blob):
        return False, "rejected_non_icp:spam_shill", meta_base

    hard_dropped, hard_reason = is_hard_dropped_profile(profile_blob, sample="")
    if hard_dropped and hard_reason != "hard_drop:non_commercial_dev":
        return False, f"rejected_hard_drop:{hard_reason}", meta_base

    anti_noise_reason = check_strict_anti_noise_rules(rec, check_username=False)
    if anti_noise_reason:
        return False, f"rejected_anti_noise:{anti_noise_reason}", meta_base

    if hard_dropped:
        hard_dropped_no_hire, hard_reason_no_hire = is_hard_dropped_profile(role_probe_blob, sample="")
        if hard_dropped_no_hire:
            return False, f"rejected_hard_drop:{hard_reason_no_hire}", meta_base

    if is_rejected_buyer_category(category):
        return False, "rejected_non_icp:rejected_category", meta_base

    buyer_type = detect_buyer_type(profile_blob, "")
    meta_base["buyer_type"] = buyer_type

    if _INSUFFICIENT_INFO_RE.search(profile_blob):
        return False, "rejected_non_icp:insufficient_product_info", meta_base

    passed_strict = bool(
        is_match(role_probe_blob, role, sample="", allow_marketing_agencies=True)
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
            has_structured_context = bool(their_angle or category or note or _effective_bio(rec) or _effective_product_desc(rec))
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

    first_name, last_name = _split_human_name(_clean_field(rec.get("live_tg_name") or rec.get("name")))
    bio_for_score = _effective_bio(rec) or their_angle or note or category
    signals = score_tg_profile_signals(
        first_name=first_name,
        last_name=last_name,
        bio=bio_for_score,
        premium=False,
    )
    raw_name_clean = strip_broken_placeholders(rec.get("live_tg_name") or rec.get("name"))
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
    """Detect `ru` vs `en` strictly from primary identity fields (website TLD, name, company, bio, site title/desc)."""
    website_fields = [
        _clean_field(rec.get(k))
        for k in ("website", "lead_url", "url", "project_url", "site")
    ]
    website_fields = [w for w in website_fields if w]
    if _has_ru_domain(website_fields):
        return "ru"

    bio_primary = (
        strip_broken_placeholders(rec.get("live_tg_bio"))
        if "live_tg_bio" in rec
        else strip_broken_placeholders(_rec_field(rec, "bio"))
    )
    if "live_tg_bio" in rec and not bio_primary:
        bio_primary = strip_broken_placeholders(_rec_field(rec, "bio"))

    primary_texts = [
        strip_broken_placeholders(rec.get("name")),
        strip_broken_placeholders(rec.get("live_tg_name")),
        strip_broken_placeholders(rec.get("company")),
        bio_primary,
        strip_broken_placeholders(rec.get("live_site_title")),
        strip_broken_placeholders(rec.get("live_site_description")),
    ]
    non_empty_primary = [t for t in primary_texts if t and _LETTER_CHAR_RE.search(t)]

    if any(_CYRILLIC_CHAR_RE.search(t) for t in non_empty_primary):
        return "ru"

    has_valid_primary_site = bool(website_fields and extract_product_links("\n".join(website_fields)))
    if non_empty_primary or has_valid_primary_site or website_fields:
        return "en"

    # Fallback to CRM notes only when ALL primary identity fields are completely empty.
    probe = {
        "their_angle": strip_broken_placeholders(rec.get("their_angle")),
        "our_angle": strip_broken_placeholders(rec.get("our_angle")),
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


_GREETING_KW_STRIP_PATTERN = (
    r"(?:привет|приветствую|здравствуй(?:те)?|"
    r"добрый[ \t]+(?:день|вечер)|доброе[ \t]+утро|hey|hi|hello)"
)
_LEADING_GREETING_STRIP_RE = re.compile(
    rf"^(?:"
    rf"[^\s,!:;?]+[ \t]*,?[ \t]+{_GREETING_KW_STRIP_PATTERN}[!.,]*"
    rf"|{_GREETING_KW_STRIP_PATTERN}(?:[ \t]*,?[ \t]+(?:"
    rf"[^\s,!:;?]+(?:[ \t]+[^\s,!:;?]+)?(?=[ \t]*[,!.]|[ \t]*$)|[^\s,!:;?]+"
    rf"))?[!.,]*"
    rf")",
    re.IGNORECASE,
)


def _sanitize_fallback_step1_greeting(
    step1_text: str,
    *,
    language: str,
    first_name: str,
) -> str:
    """Ensure deterministic fallback copy always passes validate_greeting."""
    ok_greet, _ = validate_greeting(step1_text, language)
    if ok_greet:
        return step1_text

    def _make_prefix(name: str) -> str:
        if language == "ru":
            return f"Привет, {name}!" if name else "Привет!"
        return f"Hey {name}," if name else "Hey,"

    if not has_natural_greeting(step1_text, language):
        for cand_name in (first_name, ""):
            candidate = f"{_make_prefix(cand_name)}\n\n{step1_text}".strip()
            ok_cand, _ = validate_greeting(candidate, language)
            if ok_cand:
                return candidate
        return f"{_make_prefix('')}\n\n{step1_text}".strip()

    lines = step1_text.split("\n", 1)
    first_line = lines[0]
    rest = lines[1] if len(lines) > 1 else ""
    stripped_first = _LEADING_GREETING_STRIP_RE.sub("", first_line, count=1).lstrip()
    for cand_name in (first_name, ""):
        prefix = _make_prefix(cand_name)
        if stripped_first:
            rebuilt_first = f"{prefix} {stripped_first}"
            candidate = f"{rebuilt_first}\n{rest}".strip() if rest else rebuilt_first
        else:
            candidate = f"{prefix}\n{rest}".strip() if rest else prefix
        ok_cand, _ = validate_greeting(candidate, language)
        if ok_cand:
            return candidate
    return f"{_make_prefix('')}\n\n{step1_text}".strip()


def generate_clean_recipient_copy(
    rec: Mapping[str, Any],
    *,
    buyer_type: str,
    language_override: str | None = None,
) -> dict[str, str]:
    """Generate validated SoftUGC Step 1..3 texts without `{{...}}`, forbidden legacy brand, or em-dashes."""
    language = (
        language_override
        if language_override in ("en", "ru")
        else _detect_recipient_language(rec)
    )
    copy_profile = _select_copy_profile(buyer_type, language)

    eff_bio = _effective_bio(rec)
    eff_name = strip_broken_placeholders(rec.get("live_tg_name") or rec.get("name"))
    eff_company = strip_broken_placeholders(rec.get("company"))
    first_name = resolve_greeting_first_name(eff_name, language)
    if first_name and eff_company:
        raw_norm = re.sub(r"[^a-zа-яё0-9]+", "", eff_name.casefold())
        comp_norm = re.sub(r"[^a-zа-яё0-9]+", "", eff_company.casefold())
        fn_norm = re.sub(r"[^a-zа-яё0-9]+", "", first_name.casefold())
        if comp_norm and (raw_norm == comp_norm or fn_norm == comp_norm):
            first_name = ""
    clean_lead = {
        "name": first_name,
        "company": eff_company,
        "website": _clean_field(rec.get("website") or rec.get("lead_url")),
        "category": strip_broken_placeholders(rec.get("category") or rec.get("lead_niche")),
        "their_angle": strip_broken_placeholders(rec.get("their_angle")),
        "our_angle": strip_broken_placeholders(rec.get("our_angle")),
        "hook": strip_broken_placeholders(rec.get("hook")),
        "note": strip_broken_placeholders(rec.get("note") or rec.get("lead_note")),
        "bio": eff_bio,
        "product_desc": _effective_product_desc(rec),
        "live_site_title": strip_broken_placeholders(rec.get("live_site_title")),
        "live_site_description": strip_broken_placeholders(rec.get("live_site_description")),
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
    if step1_text:
        step1_text = _sanitize_fallback_step1_greeting(
            step1_text, language=language, first_name=first_name
        )
        ok_greet, greet_reason = validate_greeting(step1_text, language)
        if not ok_greet:
            raise ValueError(f"step1_text failed greeting check ({language}): {greet_reason}")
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
        "clean_name": eff_name,
        "clean_company": clean_lead["company"],
        "clean_website": clean_lead["website"],
        "clean_category": clean_lead["category"],
        "clean_their_angle": clean_lead["their_angle"],
        "clean_our_angle": clean_lead["our_angle"],
        "clean_hook": clean_lead["hook"],
        "clean_note": clean_lead["note"],
    }


class _SiteMetaHTMLParser(HTMLParser):
    """Lightweight stdlib HTML parser extracting title, meta description, og tags, and visible text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._skip_depth = 0
        self.title_parts: list[str] = []
        self.body_parts: list[str] = []
        self.meta_description = ""
        self.og_title = ""
        self.og_description = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t in {"script", "style", "noscript"}:
            self._skip_depth += 1
        elif t == "meta":
            attr_map = {k.lower(): (v or "") for k, v in attrs if k}
            name_val = attr_map.get("name", "").strip().lower()
            prop_val = attr_map.get("property", "").strip().lower()
            content = attr_map.get("content", "").strip()
            if not content:
                return
            if name_val == "description" and not self.meta_description:
                self.meta_description = content
            elif prop_val == "og:title" or name_val == "og:title":
                if not self.og_title:
                    self.og_title = content
            elif prop_val == "og:description" or name_val == "og:description":
                if not self.og_description:
                    self.og_description = content

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        elif self._skip_depth == 0:
            self.body_parts.append(data)


def _clean_html_text(raw: str) -> str:
    txt = html.unescape(str(raw or ""))
    txt = re.sub(r"<[^>]+>", " ", txt)
    return " ".join(txt.split()).strip()


def _parse_site_metadata(html_text: str) -> tuple[str, str, str]:
    parser = _SiteMetaHTMLParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except (ValueError, TypeError) as exc:
        logger.debug("HTML parser fallback triggered: %s", exc)
    title = _clean_html_text(" ".join(parser.title_parts)) or _clean_html_text(parser.og_title)
    desc = _clean_html_text(parser.meta_description) or _clean_html_text(parser.og_description)
    body_snippet = _clean_html_text(" ".join(parser.body_parts))[:4000]
    return title, desc, body_snippet


def _fetch_commercial_site(
    url: str,
    *,
    timeout: float = 5.0,
    max_redirects: int = 5,
) -> dict[str, Any]:
    sess = requests.Session()
    sess.max_redirects = max_redirects
    try:
        resp = sess.get(
            url,
            timeout=timeout,
            allow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        return {
            "status_code": int(resp.status_code),
            "text": resp.text or "",
            "url": str(resp.url or url),
        }
    except (requests.RequestException, ValueError) as exc:
        logger.debug("Commercial site fetch failed for %s: %s", url, exc)
        return {"status_code": 0, "text": "", "url": url, "error": str(exc)[:200]}
    finally:
        sess.close()


def _normalize_site_fetch_result(raw_resp: Any, fallback_url: str) -> dict[str, Any]:
    if raw_resp is None:
        return {"status_code": 0, "text": "", "title": "", "description": "", "url": fallback_url}
    if isinstance(raw_resp, str):
        return {"status_code": 200 if raw_resp.strip() else 0, "text": raw_resp, "title": "", "description": "", "url": fallback_url}
    if isinstance(raw_resp, tuple) and len(raw_resp) >= 2:
        return {
            "status_code": int(raw_resp[0] or 0),
            "text": str(raw_resp[1] or ""),
            "title": "",
            "description": "",
            "url": fallback_url,
        }
    if isinstance(raw_resp, Mapping):
        raw_status = raw_resp.get("status_code")
        if raw_status is None:
            raw_status = raw_resp.get("status")
        body_txt = str(raw_resp.get("text") or raw_resp.get("html") or raw_resp.get("body") or "")
        explicit_title = _clean_html_text(str(raw_resp.get("title") or ""))
        explicit_desc = _clean_html_text(str(raw_resp.get("description") or raw_resp.get("meta_description") or ""))
        if raw_status is None:
            status = 200 if (body_txt.strip() or explicit_title) else 0
        else:
            status = int(raw_status)
        return {
            "status_code": status,
            "text": body_txt,
            "title": explicit_title,
            "description": explicit_desc,
            "url": str(raw_resp.get("url") or fallback_url),
        }
    status = int(getattr(raw_resp, "status_code", 0) or 0)
    body_txt = str(getattr(raw_resp, "text", "") or "")
    return {
        "status_code": status,
        "text": body_txt,
        "title": "",
        "description": "",
        "url": str(getattr(raw_resp, "url", fallback_url) or fallback_url),
    }


def _verify_single_candidate_live(
    item: Mapping[str, Any],
    rec: Mapping[str, Any],
    *,
    tme_probe_fn: Callable[[str], Mapping[str, Any]],
    site_fetch_fn: Callable[[str], Any],
    allow_no_site: bool,
) -> dict[str, Any]:
    """Verify TG handle & commercial website live, re-run anti-noise/hard-drop, and re-evaluate language."""
    updated_rec = dict(rec)
    uname = _normalize_username(item.get("username") or rec.get("username"))
    intent_priority = str(_rec_field(updated_rec, "intent_priority") or "").strip().lower()

    tg_checked = False
    site_checked = False
    live_tg_bio = ""
    live_tg_name = ""

    if uname:
        tg_checked = True
        try:
            probe = dict(tme_probe_fn(uname) or {})
        except (requests.RequestException, ValueError, RuntimeError, OSError) as exc:
            logger.debug("probe_tme_handle_web error for %s: %s", uname, exc)
            probe = {"handle": uname, "kind": "unknown", "title": "", "bio": ""}
        kind = str(probe.get("kind") or "unknown").strip().lower()
        if kind in ("missing", "not_found", "deleted", "bot", "channel"):
            norm_kind = "missing" if kind in ("not_found", "deleted") else kind
            return {
                "ok": False,
                "stage": "live_tg",
                "tg_kind": norm_kind,
                "reason": f"rejected_live_tg:{norm_kind}",
                "tg_checked": tg_checked,
                "site_checked": site_checked,
            }
        if kind == "user":
            live_tg_bio = strip_broken_placeholders(probe.get("bio"))
            live_tg_name = strip_broken_placeholders(probe.get("title") or probe.get("name"))
            updated_rec["live_tg_bio"] = live_tg_bio
            updated_rec["live_tg_name"] = live_tg_name
            fresh_blob = "\n".join(p for p in (live_tg_name, live_tg_bio) if p)
            if fresh_blob:
                if is_spam_shill(fresh_blob):
                    return {
                        "ok": False,
                        "stage": "live_tg_hard_drop",
                        "reason": "rejected_hard_drop:spam_shill",
                        "tg_checked": tg_checked,
                        "site_checked": site_checked,
                    }
                hard_dropped, hard_reason = is_hard_dropped_profile(fresh_blob, sample="")
                if hard_dropped and hard_reason != "hard_drop:non_commercial_dev":
                    return {
                        "ok": False,
                        "stage": "live_tg_hard_drop",
                        "reason": f"rejected_hard_drop:{hard_reason}",
                        "tg_checked": tg_checked,
                        "site_checked": site_checked,
                    }
                if _is_non_decision_maker_text(fresh_blob, ""):
                    return {
                        "ok": False,
                        "stage": "live_tg_anti_noise",
                        "anti_noise_key": "non_decision_maker",
                        "reason": "rejected_anti_noise:non_decision_maker",
                        "tg_checked": tg_checked,
                        "site_checked": site_checked,
                    }

    raw_site = _clean_field(
        updated_rec.get("website")
        or updated_rec.get("lead_url")
        or updated_rec.get("url")
        or updated_rec.get("project_url")
        or updated_rec.get("site")
    )
    commercial_links = extract_product_links(raw_site) if raw_site else []
    live_site_title = ""
    live_site_description = ""
    live_site_status: int | str | None = None
    dead_website = ""

    if commercial_links:
        site_checked = True
        target_url = commercial_links[0]
        if "://" not in target_url:
            target_url = f"https://{target_url}"
        try:
            raw_fetch = site_fetch_fn(target_url)
        except (requests.RequestException, ValueError, RuntimeError, OSError) as exc:
            logger.debug("site_fetch_fn error for %s: %s", target_url, exc)
            raw_fetch = {"status_code": 0, "text": ""}
        fetched = _normalize_site_fetch_result(raw_fetch, target_url)
        live_site_status = int(fetched["status_code"])
        parsed_title, parsed_desc, body_snippet = _parse_site_metadata(fetched["text"])
        live_site_title = fetched["title"] or parsed_title
        live_site_description = fetched["description"] or parsed_desc
        updated_rec["live_site_title"] = live_site_title
        updated_rec["live_site_description"] = live_site_description
        updated_rec["live_site_status"] = live_site_status

        parked_blob = "\n".join(
            p for p in (live_site_title, live_site_description, body_snippet) if p
        )
        is_parked = bool(parked_blob and _PARKED_OR_FOR_SALE_SITE_RE.search(parked_blob))
        site_ok = (200 <= live_site_status < 400) and not is_parked
        if not site_ok:
            if intent_priority != "high":
                if is_parked:
                    site_fail_reason = "rejected_live_site:parked_or_for_sale"
                elif live_site_status == 0:
                    site_fail_reason = "rejected_live_site:unreachable"
                else:
                    site_fail_reason = f"rejected_live_site:http_{live_site_status}"
                return {
                    "ok": False,
                    "stage": "live_site",
                    "reason": site_fail_reason,
                    "tg_checked": tg_checked,
                    "site_checked": site_checked,
                }
            live_site_title = ""
            live_site_description = ""
            live_site_status = "dead_rescued"
            dead_website = str(updated_rec.get("website") or raw_site or "")
            updated_rec["dead_website"] = dead_website
            updated_rec["website"] = ""
            for url_key in ("lead_url", "url", "project_url", "site"):
                if updated_rec.get(url_key):
                    updated_rec[url_key] = ""
            updated_rec["live_site_title"] = ""
            updated_rec["live_site_description"] = ""
            updated_rec["live_site_status"] = "dead_rescued"

    ok_icp, icp_reason, icp_meta = evaluate_recipient_icp(
        updated_rec, allow_no_site=allow_no_site
    )
    if not ok_icp:
        stage = "live_tg_hard_drop" if icp_reason.startswith("rejected_hard_drop:") else "live_tg_anti_noise"
        anti_key = (
            icp_reason.split(":", 1)[1]
            if icp_reason.startswith("rejected_anti_noise:")
            else None
        )
        return {
            "ok": False,
            "stage": stage,
            "anti_noise_key": anti_key,
            "reason": icp_reason,
            "tg_checked": tg_checked,
            "site_checked": site_checked,
        }

    return {
        "ok": True,
        "updated_rec": updated_rec,
        "icp_meta": icp_meta,
        "live_tg_bio": live_tg_bio,
        "live_tg_name": live_tg_name,
        "live_site_title": live_site_title,
        "live_site_description": live_site_description,
        "live_site_status": live_site_status,
        "dead_website": dead_website,
        "tg_checked": tg_checked,
        "site_checked": site_checked,
    }


def _invoke_llm_fn(
    llm_fn: Callable[..., Any] | None,
    messages: list[dict[str, str]],
) -> tuple[str, str]:
    if llm_fn is None:
        return chat_with_model(
            messages, max_tokens=2400, temperature=0.45, timeout=45
        )
    sig = inspect.signature(llm_fn)
    params = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    if accepts_kwargs or "max_tokens" in params:
        kwargs["max_tokens"] = 2400
    if accepts_kwargs or "temperature" in params:
        kwargs["temperature"] = 0.45
    if accepts_kwargs or "timeout" in params:
        kwargs["timeout"] = 45
    res = llm_fn(messages, **kwargs)
    if isinstance(res, tuple):
        content = str(res[0] or "") if len(res) >= 1 else ""
        model_used = str(res[1] or "custom") if len(res) >= 2 else "custom"
        return content, model_used
    if isinstance(res, Mapping):
        content = str(res.get("content") or res.get("text") or res.get("step1_text") or "")
        model_used = str(res.get("model") or "custom")
        return content, model_used
    return str(res or ""), "custom"


def _has_natural_greeting(text: str, expected_language: str) -> bool:
    return has_natural_greeting(text, expected_language)


def _has_all_caps_greeting_name(text: str) -> bool:
    return has_all_caps_greeting_name(text)


def _has_latin_name_in_ru_greeting(text: str) -> bool:
    return has_latin_name_in_ru_greeting(text)


def _has_non_person_greeting_name(text: str, expected_language: str) -> bool:
    return has_non_person_greeting_name(text, expected_language)


def _build_personalize_messages(item: Mapping[str, Any]) -> list[dict[str, str]]:
    language = "ru" if item.get("language") == "ru" else "en"
    buyer_type = str(item.get("buyer_type") or "buyer")
    raw_name = strip_broken_placeholders(item.get("live_tg_name") or item.get("name"))
    first_name = resolve_greeting_first_name(raw_name, language)
    company = str(item.get("company") or "").strip()
    if first_name and company:
        raw_norm = re.sub(r"[^a-zа-яё0-9]+", "", raw_name.casefold())
        comp_norm = re.sub(r"[^a-zа-яё0-9]+", "", company.casefold())
        fn_norm = re.sub(r"[^a-zа-яё0-9]+", "", first_name.casefold())
        if comp_norm and (raw_norm == comp_norm or fn_norm == comp_norm):
            first_name = ""
    website = str(item.get("website") or "").strip()
    live_site_title = str(item.get("live_site_title") or "").strip()
    live_site_desc = str(item.get("live_site_description") or "").strip()
    live_tg_bio = str(item.get("live_tg_bio") or item.get("bio") or "").strip()
    product_desc = str(item.get("product_desc") or "").strip()
    their_angle = str(item.get("their_angle") or "").strip()

    if buyer_type == "agency":
        softugc_pitch = (
            "SoftUGC white-label AI UGC & organic short-form video engine "
            "(183.5M organic views over 90 days across US/EU consumer apps & ecom, "
            "letting agencies resell creator-free reels capacity with healthy margin)"
        )
    else:
        softugc_pitch = (
            "SoftUGC organic AI short-form distribution engine on owned account networks "
            "(183.5M organic short-form views over 90 days across US/EU consumer apps & ecom, "
            "no manual shoots, 13-40x cheaper than standard clippers)"
        )

    lang_instruction = (
        "Write strictly in natural, sharp Russian (ru)."
        if language == "ru"
        else "Write strictly in natural, sharp English (en)."
    )
    sys_prompt = (
        "You write ultra-concise, high-signal B2B Telegram outreach messages for SoftUGC.\n"
        f"{lang_instruction}\n"
        "Requirements:\n"
        "- ALWAYS start with a short, natural Telegram greeting:\n"
        "  * If first_name is non-empty, use that exact first_name in the greeting: "
        "'<first_name>, привет!' or 'Привет, <first_name>!' in Russian (target_language == 'ru'); "
        "'Hey <first_name>,' in English (target_language == 'en').\n"
        "  * For Russian (target_language == 'ru'): NEVER write Latin letters in the Russian greeting "
        "(use Cyrillic only!).\n"
        "  * If first_name == '', NEVER guess, transliterate, or invent a name, and NEVER greet with a "
        "brand, company, or handle name - start naturally with 'Привет!' (ru) or 'Hey,' (en).\n"
        "  * Never start directly with a pitch without a greeting, and never write the name in ALL CAPS.\n"
        "- Write 3 to 4 crisp, human sentences.\n"
        "- Total length MUST be strictly between 110 and 560 characters.\n"
        "- Reference concrete real facts from the prospect's site title/description, TG bio, company, or product.\n"
        "- Connect cleanly to SoftUGC (183.5M organic short-form views over 90 days across US/EU consumer apps & ecom"
        + ("; white-label UGC engine for client retainers" if buyer_type == "agency" else "")
        + ").\n"
        "- End with a soft, low-friction CTA question (e.g. offering 3 demo reels tailored to their brand).\n"
        "- Never expand, transliterate, or guess a different/gendered name from a short or Latin first name; "
        "use the exact provided first_name or omit the name ('Привет!' / 'Hey,').\n"
        "- FORBIDDEN: cliché openers ('I hope this finds you well', 'I hope you are doing great', 'My name is...', "
        "'Меня зовут... я из компании...', 'Доброго времени суток', 'just checking in', 'sorry to bother').\n"
        "- FORBIDDEN characters/tokens: em-dash '—', double-hyphen '--', braces '{{' or '}}', or any legacy brand name.\n"
        "- Output ONLY the message text with no quotes, markdown, or explanation."
    )
    context_payload = {
        "target_language": language,
        "buyer_type": buyer_type,
        "first_name": first_name,
        "company": company,
        "website": website,
        "live_site_title": live_site_title,
        "live_site_description": live_site_desc,
        "live_tg_bio": live_tg_bio,
        "product_desc": product_desc,
        "notes_hint": their_angle if not _is_generic_ru_crm_note(their_angle) else "",
        "softugc_offer": softugc_pitch,
    }
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": json.dumps(context_payload, ensure_ascii=False)},
    ]


def _strip_llm_wrapping(raw_text: str) -> str:
    txt = str(raw_text or "").strip()
    if txt.startswith("```") and txt.endswith("```"):
        lines = txt.splitlines()
        if len(lines) >= 3:
            txt = "\n".join(lines[1:-1]).strip()
    if len(txt) >= 2 and txt[0] == txt[-1] and txt[0] in ('"', "'"):
        txt = txt[1:-1].strip()
    return txt


def _validate_llm_personalized_step1(
    raw_text: str,
    *,
    expected_language: str,
) -> tuple[bool, str, str]:
    txt = _strip_llm_wrapping(raw_text)
    if not txt:
        return False, "empty output", ""
    if _LEGACY_BRAND_RE.search(txt):
        return False, "contains forbidden legacy brand", txt
    if "—" in txt or "--" in txt:
        return False, "contains forbidden dash ('—' or '--')", txt
    if "{{" in txt or "}}" in txt:
        return False, "contains unrendered placeholder braces '{{'", txt
    if _INSUFFICIENT_INFO_RE.search(txt):
        return False, "contains insufficient info refusal", txt
    if len(txt) < 110 or len(txt) > 560:
        return False, f"length {len(txt)} must be within 110..560 chars", txt
    if not re.search(r'[.?!][)"»\']*$', txt):
        return False, "truncated output (missing terminal punctuation .?!)", txt
    ok_greet, greet_reason = validate_greeting(txt, expected_language)
    if not ok_greet:
        return False, greet_reason, txt
    ok_lang, lang_reason = check_copy_language(txt, expected_language)  # type: ignore[arg-type]
    if not ok_lang:
        return False, f"language check failed ({expected_language}): {lang_reason}", txt
    return True, "", txt


def _personalize_single_candidate_llm(
    item: Mapping[str, Any],
    *,
    llm_fn: Callable[..., Any] | None,
) -> dict[str, Any]:
    """Run LLM personalization with strict validator and 1 retry (max_attempts=2)."""
    language = "ru" if item.get("language") == "ru" else "en"
    messages = _build_personalize_messages(item)
    first_name_hint = ""
    try:
        first_name_hint = str(json.loads(messages[1]["content"]).get("first_name") or "")
    except (ValueError, TypeError, IndexError) as exc:
        logger.debug("Could not parse first_name hint for retry feedback: %s", exc)
    last_reason = ""
    model_used = ""

    for attempt in range(1, 3):
        try:
            raw_out, model_used = _invoke_llm_fn(llm_fn, list(messages))
        except (RuntimeError, ValueError, OSError, TimeoutError) as exc:
            last_reason = f"llm_error:{exc}"
            logger.warning(
                "LLM personalize attempt %d failed for recipient=%s: %s",
                attempt,
                item.get("recipient_id"),
                exc,
            )
            if attempt == 1:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Previous attempt failed ({last_reason}). "
                            "Output strictly the clean personalized outreach message starting with a natural opening greeting "
                            "(normal-cased name, never ALL CAPS), 110-560 chars."
                        ),
                    }
                )
            continue

        ok_valid, reason, clean_txt = _validate_llm_personalized_step1(
            raw_out, expected_language=language
        )
        if ok_valid:
            return {
                "ok": True,
                "step1_text": clean_txt,
                "model": model_used,
                "attempts": attempt,
            }
        last_reason = reason
        if attempt == 1:
            is_latin_ru_err = language == "ru" and has_latin_name_in_ru_greeting(clean_txt)
            is_non_person_err = has_non_person_greeting_name(clean_txt, language)
            if first_name_hint:
                greeting_guidance = (
                    f"Either use the exact provided Cyrillic/clean first_name '{first_name_hint}' "
                    "(Cyrillic only for ru, normal-cased, never ALL CAPS) or omit the name ('Привет!' / 'Hey,')."
                )
            else:
                greeting_guidance = (
                    "Either use the exact provided Cyrillic/clean first_name (none provided here) "
                    "or omit the name completely and start with 'Привет!' (ru) / 'Hey,' (en) - "
                    "NEVER invent, transliterate, or use a brand/company/handle/Latin name in the greeting."
                )
            err_tags = []
            if is_latin_ru_err:
                err_tags.append("latin_name_in_ru_greeting")
            if is_non_person_err:
                err_tags.append("non_person_greeting_name")
            tag_prefix = f"[{', '.join(err_tags)}] " if err_tags else ""
            messages.append({"role": "assistant", "content": raw_out})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Validation failed: {tag_prefix}{reason}. Rewrite strictly fixing that issue: "
                        f"ALWAYS start with a natural opening greeting ('Hey <Name>,' or 'Hey,' for en; "
                        f"'<Name>, привет!' or 'Привет!' for ru) using a normal-cased name (never ALL CAPS). "
                        f"{greeting_guidance} "
                        f"Length 110-560 chars, end cleanly with punctuation (.?!), language={language}, ZERO '—', ZERO '--', "
                        "ZERO '{{', and NO forbidden old brand name. Output ONLY the message text."
                    ),
                }
            )

    return {
        "ok": False,
        "reason": last_reason or "validation_failed",
        "model": model_used,
        "attempts": 2,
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
                        "name": pick.get("name") or "",
                        "company": pick["company"],
                        "website": pick.get("website") or "",
                        "language": pick["language"],
                        "buyer_type": pick["buyer_type"],
                        "copy_profile": pick["copy_profile"],
                        "tier": pick["tier"],
                        "personalization_source": pick.get("personalization_source", "deterministic"),
                        "llm_model": pick.get("llm_model") or "",
                        "live_tg_bio": pick.get("live_tg_bio") or "",
                        "live_tg_name": pick.get("live_tg_name") or "",
                        "live_site_title": pick.get("live_site_title") or "",
                        "live_site_description": pick.get("live_site_description") or "",
                        "live_site_status": pick.get("live_site_status"),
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


def _load_existing_campaign_recipients_map(
    conn: Any, campaign_id: int
) -> tuple[
    dict[str, dict[str, Any]],
    dict[int, dict[str, Any]],
    dict[int, dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    by_u: dict[str, dict[str, Any]] = {}
    by_l: dict[int, dict[str, Any]] = {}
    by_t: dict[int, dict[str, Any]] = {}
    by_p: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        """
        SELECT id, username, lead_id, telegram_user_id, phone,
               current_step, status, step1_text, extra_json
        FROM campaign_recipients
        WHERE campaign_id = ?
        """,
        (int(campaign_id),),
    ).fetchall():
        row_d = as_dict(r)
        uname, lid, tg_uid, ph = _identity_keys(
            username=row_d.get("username"),
            lead_id=row_d.get("lead_id"),
            telegram_user_id=row_d.get("telegram_user_id"),
            phone=row_d.get("phone"),
        )
        if uname and uname not in by_u:
            by_u[uname] = row_d
        if lid is not None and lid not in by_l:
            by_l[lid] = row_d
        if tg_uid is not None and tg_uid not in by_t:
            by_t[tg_uid] = row_d
        if ph and ph not in by_p:
            by_p[ph] = row_d
    return by_u, by_l, by_t, by_p


def _load_peer_profile_bios(conn: Any) -> tuple[dict[int, str], dict[str, str]]:
    by_peer_id: dict[int, str] = {}
    by_uname: dict[str, str] = {}
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'peer_profiles'"
    ).fetchone()
    if has_tbl is None:
        return by_peer_id, by_uname
    pp_cols = _table_columns(conn, "peer_profiles")
    if "bio" not in pp_cols:
        return by_peer_id, by_uname
    for row in conn.execute(
        "SELECT peer_id, username, bio FROM peer_profiles WHERE bio IS NOT NULL AND trim(bio) != ''"
    ).fetchall():
        bio_val = _clean_field(row["bio"])
        if not bio_val:
            continue
        pid = safe_int(row["peer_id"])
        if pid is not None and pid > 0 and pid not in by_peer_id:
            by_peer_id[pid] = bio_val
        uname = _normalize_username(row["username"]).lower()
        if uname and uname not in by_uname:
            by_uname[uname] = bio_val
    return by_peer_id, by_uname


def _enrich_recipient_dict(
    rec: dict[str, Any],
    *,
    peer_bios_by_id: Mapping[int, str],
    peer_bios_by_uname: Mapping[str, str],
) -> dict[str, Any]:
    extra = _extract_extra_dict(rec)
    for key in (
        "bio",
        "product_desc",
        "what_they_do",
        "role",
        "title",
        "intent_priority",
        "live_tg_bio",
        "live_tg_name",
        "live_site_title",
        "live_site_description",
        "live_site_status",
    ):
        cur = rec.get(key)
        if (cur is None or not str(cur).strip()) and key in extra and extra[key] not in (None, ""):
            rec[key] = extra[key]
    if not str(rec.get("bio") or "").strip():
        tg_uid = safe_int(rec.get("telegram_user_id"))
        uname = _normalize_username(rec.get("username")).lower()
        bio_hit = (
            (peer_bios_by_id.get(tg_uid) if tg_uid is not None else None)
            or (peer_bios_by_uname.get(uname) if uname else None)
        )
        if bio_hit:
            rec["bio"] = bio_hit
    return rec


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
    verify_live: bool = False,
    personalize_llm: bool = False,
    http_session: requests.Session | None = None,
    tme_probe_fn: Callable[[str], Mapping[str, Any]] | None = None,
    site_fetch_fn: Callable[[str], Any] | None = None,
    llm_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Scan old non-OFM campaigns, classify 5 buckets, filter ICP/anti-noise, verify live, and optionally personalize/apply."""
    if personalize_llm:
        _load_dotenv_if_needed()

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
        peer_bios_by_id, peer_bios_by_uname = _load_peer_profile_bios(conn)

        rec_cols = _table_columns(conn, "campaign_recipients")
        lead_cols = _table_columns(conn, "leads")
        read_at_expr = "cr.read_at" if "read_at" in rec_cols else "NULL AS read_at"
        lead_niche_expr = "l.niche AS lead_niche" if "niche" in lead_cols else "NULL AS lead_niche"
        lead_url_expr = "l.url AS lead_url" if "url" in lead_cols else "NULL AS lead_url"
        lead_note_expr = "l.note AS lead_note" if "note" in lead_cols else "NULL AS lead_note"
        lead_desc_expr = (
            "l.description AS lead_description"
            if "description" in lead_cols
            else "NULL AS lead_description"
        )

        bucket_totals: Counter[str] = Counter({b: 0 for b in ALL_BUCKETS})
        rejection_reasons: Counter[str] = Counter()
        anti_noise_counters: dict[str, int] = {
            reason: 0 for reason in ANTI_NOISE_REASONS
        }
        anti_noise_counters["rejected_invalid_username"] = 0
        rejected_invalid_username = 0
        wa_only_skipped_tg = 0
        rejected_live_tg: dict[str, int] = {
            "total": 0,
            "missing": 0,
            "bot": 0,
            "channel": 0,
            "post_live_hard_drop": 0,
            "post_live_anti_noise": 0,
        }
        rejected_live_site = 0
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
                "rejected_anti_noise": 0,
                "rejected_non_icp": 0,
                "rejected_live": 0,
            }

            rec_rows = conn.execute(
                f"""
                SELECT cr.*, {read_at_expr},
                       {lead_niche_expr}, {lead_url_expr}, {lead_note_expr}, {lead_desc_expr}
                FROM campaign_recipients cr
                LEFT JOIN leads l ON l.id = cr.lead_id
                WHERE cr.campaign_id = ?
                ORDER BY cr.id ASC
                """,
                (cid,),
            ).fetchall()

            for rr in rec_rows:
                rec = _enrich_recipient_dict(
                    as_dict(rr),
                    peer_bios_by_id=peer_bios_by_id,
                    peer_bios_by_uname=peer_bios_by_uname,
                )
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

                if bucket == "skip_unverifiable_no_contact":
                    if _has_invalid_raw_username(rec):
                        rejected_invalid_username += 1
                        anti_noise_counters["invalid_tg_username"] += 1
                        anti_noise_counters["rejected_invalid_username"] += 1
                        rejection_reasons["rejected_anti_noise:invalid_tg_username"] += 1
                        camp_stat["rejected_anti_noise"] += 1
                        camp_stat["rejected_non_icp"] += 1
                    continue

                if bucket not in ("never_sent_candidate", "unread_sent_candidate"):
                    continue

                clean_uname = _normalize_username(rec.get("username"))
                clean_phone = _normalize_phone(rec.get("phone"))
                tg_uid = safe_int(rec.get("telegram_user_id"))
                if tg_uid is not None and tg_uid <= 0:
                    tg_uid = None
                lead_id = safe_int(rec.get("lead_id"))

                if _has_invalid_raw_username(rec):
                    rejected_invalid_username += 1
                    anti_noise_counters["invalid_tg_username"] += 1
                    anti_noise_counters["rejected_invalid_username"] += 1
                    if clean_phone and tg_uid is None:
                        wa_only_skipped_tg += 1
                        anti_noise_counters["wa_only_skipped_tg"] += 1
                    rejection_reasons["rejected_anti_noise:invalid_tg_username"] += 1
                    camp_stat["rejected_anti_noise"] += 1
                    camp_stat["rejected_non_icp"] += 1
                    continue

                if not clean_uname and tg_uid is None and clean_phone:
                    wa_only_skipped_tg += 1
                    anti_noise_counters["wa_only_skipped_tg"] += 1
                    rejection_reasons["rejected_anti_noise:wa_only_skipped_tg"] += 1
                    camp_stat["rejected_anti_noise"] += 1
                    camp_stat["rejected_non_icp"] += 1
                    continue

                ok_icp, icp_reason, icp_meta = evaluate_recipient_icp(
                    rec, allow_no_site=allow_no_site
                )
                if not ok_icp:
                    rejection_reasons[icp_reason] += 1
                    if icp_reason.startswith("rejected_hard_drop:"):
                        camp_stat["rejected_hard_drop"] += 1
                    elif icp_reason.startswith("rejected_anti_noise:"):
                        key_name = icp_reason.split(":", 1)[1]
                        if key_name in anti_noise_counters:
                            anti_noise_counters[key_name] += 1
                        camp_stat["rejected_anti_noise"] += 1
                        camp_stat["rejected_non_icp"] += 1
                    else:
                        camp_stat["rejected_non_icp"] += 1
                    continue

                entry: dict[str, Any] = {
                    "recipient_id": int(rec["id"]),
                    "campaign_id": cid,
                    "bucket": bucket,
                    "lead_id": lead_id,
                    "telegram_user_id": tg_uid,
                    "username": clean_uname or None,
                    "phone": clean_phone or None,
                    "name": strip_broken_placeholders(rec.get("name")),
                    "company": strip_broken_placeholders(rec.get("company")),
                    "website": _clean_field(rec.get("website") or rec.get("lead_url")),
                    "category": strip_broken_placeholders(rec.get("category") or rec.get("lead_niche")),
                    "their_angle": strip_broken_placeholders(rec.get("their_angle")),
                    "our_angle": strip_broken_placeholders(rec.get("our_angle")),
                    "hook": strip_broken_placeholders(rec.get("hook")),
                    "note": strip_broken_placeholders(rec.get("note") or rec.get("lead_note")),
                    "bio": _effective_bio(rec),
                    "product_desc": _effective_product_desc(rec),
                    "live_tg_bio": "",
                    "live_tg_name": "",
                    "live_site_title": "",
                    "live_site_description": "",
                    "live_site_status": None,
                    "buyer_type": icp_meta["buyer_type"],
                    "role": icp_meta["role"],
                    "tier": icp_meta["tier"],
                    "profile_quality_score": icp_meta["profile_quality_score"],
                    "_rec": rec,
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
        cross_filtered_candidates: list[dict[str, Any]] = []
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
            cross_filtered_candidates.append(item)

        # Optional parallel live verification (t.me handle probe + commercial website fetch)
        live_tg_checked = 0
        live_tg_passed = 0
        live_site_checked = 0
        live_site_passed = 0

        if verify_live and cross_filtered_candidates:
            eff_tme_probe = tme_probe_fn or probe_tme_handle_web
            eff_site_fetch = site_fetch_fn or _fetch_commercial_site
            live_results: list[dict[str, Any] | None] = [None] * len(cross_filtered_candidates)

            with ThreadPoolExecutor(max_workers=10) as pool:
                future_to_idx = {
                    pool.submit(
                        _verify_single_candidate_live,
                        item,
                        item["_rec"],
                        tme_probe_fn=eff_tme_probe,
                        site_fetch_fn=eff_site_fetch,
                        allow_no_site=allow_no_site,
                    ): idx
                    for idx, item in enumerate(cross_filtered_candidates)
                }
                for fut in as_completed(future_to_idx):
                    idx = future_to_idx[fut]
                    live_results[idx] = fut.result()

            verified_candidates: list[dict[str, Any]] = []
            for item, res in zip(cross_filtered_candidates, live_results):
                assert res is not None
                if res.get("tg_checked"):
                    live_tg_checked += 1
                if res.get("site_checked"):
                    live_site_checked += 1
                if not res["ok"]:
                    reason = str(res["reason"])
                    rejection_reasons[reason] += 1
                    cstat = per_campaign_stats[str(item["campaign_id"])]
                    cstat["rejected_live"] += 1
                    if item["bucket"] == "unread_sent_candidate":
                        cstat["qualified_unread"] = max(0, cstat["qualified_unread"] - 1)
                    else:
                        cstat["qualified_never_sent"] = max(0, cstat["qualified_never_sent"] - 1)

                    stage = res.get("stage")
                    if stage == "live_tg":
                        tg_kind = str(res.get("tg_kind") or "missing")
                        rejected_live_tg["total"] += 1
                        if tg_kind in rejected_live_tg:
                            rejected_live_tg[tg_kind] += 1
                        cstat["rejected_non_icp"] += 1
                    elif stage == "live_tg_hard_drop":
                        rejected_live_tg["total"] += 1
                        rejected_live_tg["post_live_hard_drop"] += 1
                        cstat["rejected_hard_drop"] += 1
                    elif stage == "live_tg_anti_noise":
                        rejected_live_tg["total"] += 1
                        rejected_live_tg["post_live_anti_noise"] += 1
                        anti_key = res.get("anti_noise_key")
                        if anti_key and anti_key in anti_noise_counters:
                            anti_noise_counters[anti_key] += 1
                        cstat["rejected_anti_noise"] += 1
                        cstat["rejected_non_icp"] += 1
                    elif stage == "live_site":
                        rejected_live_site += 1
                        cstat["rejected_non_icp"] += 1
                    else:
                        cstat["rejected_non_icp"] += 1
                    continue

                if res.get("tg_checked"):
                    live_tg_passed += 1
                if res.get("site_checked"):
                    live_site_passed += 1
                item["_rec"] = res["updated_rec"]
                icp_meta = res["icp_meta"]
                item["buyer_type"] = icp_meta["buyer_type"]
                item["role"] = icp_meta["role"]
                item["tier"] = icp_meta["tier"]
                item["profile_quality_score"] = icp_meta["profile_quality_score"]
                item["live_tg_bio"] = res["live_tg_bio"]
                item["live_tg_name"] = res["live_tg_name"]
                item["live_site_title"] = res["live_site_title"]
                item["live_site_description"] = res["live_site_description"]
                item["live_site_status"] = res["live_site_status"]
                if res.get("dead_website"):
                    item["dead_website"] = res["dead_website"]
                if res["live_tg_bio"]:
                    item["bio"] = res["live_tg_bio"]
                verified_candidates.append(item)
        else:
            verified_candidates = cross_filtered_candidates

        # Generate validated deterministic copy (uses updated live fields & fixed _detect_recipient_language)
        copy_ready_candidates: list[dict[str, Any]] = []
        for item in verified_candidates:
            rec_obj = item.pop("_rec")
            try:
                copy_info = generate_clean_recipient_copy(
                    rec_obj, buyer_type=str(item["buyer_type"])
                )
            except ValueError as exc:
                reason = f"rejected_non_icp:copy_guard_failed:{exc}"
                rejection_reasons[reason] += 1
                cstat = per_campaign_stats[str(item["campaign_id"])]
                cstat["rejected_non_icp"] += 1
                if item["bucket"] == "unread_sent_candidate":
                    cstat["qualified_unread"] = max(0, cstat["qualified_unread"] - 1)
                else:
                    cstat["qualified_never_sent"] = max(0, cstat["qualified_never_sent"] - 1)
                continue

            item.update(
                {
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
                    "step1_text": copy_info["step1_text"],
                    "step2_text": copy_info["step2_text"],
                    "step3_text": copy_info["step3_text"],
                    "personalization_source": "deterministic",
                    "llm_model": "",
                }
            )
            copy_ready_candidates.append(item)

        # Optional parallel LLM deep personalization (ThreadPoolExecutor(max_workers=6))
        personalized_llm_count = 0
        personalized_fallback_count = 0
        llm_retried_count = 0

        if personalize_llm and copy_ready_candidates:
            llm_results: list[dict[str, Any] | None] = [None] * len(copy_ready_candidates)
            with ThreadPoolExecutor(max_workers=6) as pool:
                future_to_idx = {
                    pool.submit(_personalize_single_candidate_llm, item, llm_fn=llm_fn): idx
                    for idx, item in enumerate(copy_ready_candidates)
                }
                for fut in as_completed(future_to_idx):
                    idx = future_to_idx[fut]
                    llm_results[idx] = fut.result()

            for item, p_res in zip(copy_ready_candidates, llm_results):
                assert p_res is not None
                if int(p_res.get("attempts") or 1) > 1:
                    llm_retried_count += 1
                if p_res["ok"]:
                    item["step1_text"] = p_res["step1_text"]
                    item["personalization_source"] = "llm"
                    item["llm_model"] = str(p_res.get("model") or "")
                    personalized_llm_count += 1
                else:
                    item["personalization_source"] = "deterministic_fallback"
                    item["llm_fallback_reason"] = str(p_res.get("reason") or "validation_failed")
                    personalized_fallback_count += 1

        qualified_unread_to_revoke: list[dict[str, Any]] = []
        qualified_never_sent: list[dict[str, Any]] = []
        for item in copy_ready_candidates:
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
            "personalized_llm_count": personalized_llm_count,
            "personalized_fallback_count": personalized_fallback_count,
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
            "updated_personalized": 0,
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
                    by_u, by_l, by_t, by_p = _load_existing_campaign_recipients_map(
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
                        existing_row = (
                            (by_u.get(uname) if uname else None)
                            or (by_l.get(lid) if lid is not None else None)
                            or (by_t.get(tg_uid) if tg_uid is not None else None)
                            or (by_p.get(ph) if ph else None)
                        )

                        extra_meta: dict[str, Any] = {
                            "reengaged_from_campaign_id": int(item["campaign_id"]),
                            "reengaged_from_recipient_id": int(item["recipient_id"]),
                            "reengage_bucket": item["bucket"],
                            "buyer_type": item["buyer_type"],
                            "tier": item["tier"],
                            "copy_profile": item["copy_profile"],
                            "personalization_source": item.get("personalization_source", "deterministic"),
                        }
                        if item.get("llm_model"):
                            extra_meta["llm_model"] = item["llm_model"]
                        if item.get("live_tg_bio"):
                            extra_meta["live_tg_bio"] = item["live_tg_bio"]
                        if item.get("live_tg_name"):
                            extra_meta["live_tg_name"] = item["live_tg_name"]
                        if item.get("live_site_title"):
                            extra_meta["live_site_title"] = item["live_site_title"]
                        if item.get("live_site_description"):
                            extra_meta["live_site_description"] = item["live_site_description"]
                        if item.get("live_site_status") is not None:
                            extra_meta["live_site_status"] = item["live_site_status"]
                        if item.get("dead_website"):
                            extra_meta["dead_website"] = item["dead_website"]
                        if item.get("wa_url"):
                            extra_meta["wa_url"] = item["wa_url"]
                        if item.get("retry_strategy"):
                            extra_meta["retry_strategy"] = item["retry_strategy"]

                        if existing_row is not None:
                            if (
                                personalize_llm
                                and item.get("personalization_source") == "llm"
                                and int(existing_row.get("current_step") or 0) == 0
                                and str(existing_row.get("status") or "") == "pending"
                                and str(existing_row.get("step1_text") or "") != item["step1_text"]
                            ):
                                conn.execute(
                                    """
                                    UPDATE campaign_recipients
                                    SET step1_text = ?, step2_text = ?, step3_text = ?,
                                        extra_json = ?, updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (
                                        item["step1_text"],
                                        item["step2_text"] or None,
                                        item["step3_text"] or None,
                                        json.dumps(extra_meta, ensure_ascii=False),
                                        now_ts,
                                        int(existing_row["id"]),
                                    ),
                                )
                                existing_row["step1_text"] = item["step1_text"]
                                apply_results["updated_personalized"] += 1
                            else:
                                apply_results["skipped_duplicates"] += 1
                            continue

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
                        new_stub = {
                            "id": -1,
                            "current_step": 0,
                            "status": "pending",
                            "step1_text": item["step1_text"],
                        }
                        if uname:
                            by_u[uname] = new_stub
                        if lid is not None:
                            by_l[lid] = new_stub
                        if tg_uid is not None:
                            by_t[tg_uid] = new_stub
                        if ph:
                            by_p[ph] = new_stub
                        inserted_cnt += 1
                    if lang_key == "en":
                        apply_results["inserted_en"] = inserted_cnt
                    else:
                        apply_results["inserted_ru"] = inserted_cnt
                conn.commit()
    finally:
        conn.close()

    live_verification_summary = {
        "enabled": bool(verify_live),
        "tg_checked": live_tg_checked,
        "tg_passed": live_tg_passed,
        "site_checked": live_site_checked,
        "site_passed": live_site_passed,
        "rejected_live_tg": dict(rejected_live_tg),
        "rejected_live_site": rejected_live_site,
    }
    llm_personalization_summary = {
        "enabled": bool(personalize_llm),
        "personalized_llm_count": personalized_llm_count,
        "personalized_fallback_count": personalized_fallback_count,
        "retried_count": llm_retried_count,
    }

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
        "anti_noise_counters": anti_noise_counters,
        "rejected_invalid_username": rejected_invalid_username,
        "wa_only_skipped_tg": wa_only_skipped_tg,
        "rejected_live_tg": dict(rejected_live_tg),
        "rejected_live_site": rejected_live_site,
        "live_verification": live_verification_summary,
        "personalized_llm_count": personalized_llm_count,
        "personalized_fallback_count": personalized_fallback_count,
        "llm_personalization": llm_personalization_summary,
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


def refresh_paused_reengage_copy(
    db_path: str | Path,
    *,
    llm_fn: Callable[..., Any] | None = None,
    max_workers: int = 6,
    report_out: str | Path | None = None,
    only_invalid: bool = False,
) -> dict[str, Any]:
    """Re-personalize Step 1 copy for paused EN/RU re-engagement campaigns (current_step=0 only)."""
    _load_dotenv_if_needed()
    eff_db_path = Path(db_path)
    if not eff_db_path.is_file():
        raise FileNotFoundError(f"CRM database not found: {eff_db_path}")

    conn = connect(eff_db_path)
    try:
        camp_cols = _table_columns(conn, "campaigns")
        lang_expr = "language" if "language" in camp_cols else "'' AS language"
        cp_expr = "copy_profile" if "copy_profile" in camp_cols else "'' AS copy_profile"
        camp_rows = conn.execute(
            f"""
            SELECT id, name, status, {lang_expr}, {cp_expr}
            FROM campaigns
            WHERE name IN (?, ?)
            ORDER BY id ASC
            """,
            (TARGET_CAMPAIGN_EN, TARGET_CAMPAIGN_RU),
        ).fetchall()

        paused_camps: list[dict[str, Any]] = []
        skipped_non_paused: list[dict[str, Any]] = []
        for crow in camp_rows:
            cdict = as_dict(crow)
            cstatus = str(cdict.get("status") or "").strip().lower()
            if cstatus != "paused":
                logger.warning(
                    "Refusing non-paused campaign id=%s name=%r status=%r",
                    cdict.get("id"),
                    cdict.get("name"),
                    cdict.get("status"),
                )
                skipped_non_paused.append(
                    {
                        "campaign_id": int(cdict["id"]),
                        "name": str(cdict.get("name") or ""),
                        "status": str(cdict.get("status") or ""),
                        "reason": "campaign_not_paused",
                    }
                )
                continue
            paused_camps.append(cdict)

        rec_cols = _table_columns(conn, "campaign_recipients")
        wanted_cols = (
            "id",
            "username",
            "name",
            "company",
            "website",
            "category",
            "their_angle",
            "our_angle",
            "hook",
            "note",
            "step1_text",
            "step2_text",
            "step3_text",
            "extra_json",
        )
        col_sql = ", ".join(
            c if c in rec_cols else f"NULL AS {c}" for c in wanted_cols
        )

        items: list[dict[str, Any]] = []
        per_campaign_counts: dict[str, dict[str, Any]] = {}
        skipped_valid_count = 0
        for camp in paused_camps:
            cid = int(camp["id"])
            cname = str(camp.get("name") or "")
            camp_lang = (
                "ru"
                if (
                    cname == TARGET_CAMPAIGN_RU
                    or str(camp.get("language") or "").strip().lower() == "ru"
                )
                else "en"
            )
            per_campaign_counts[str(cid)] = {
                "campaign_id": cid,
                "name": cname,
                "status": "paused",
                "language": camp_lang,
                "refreshed_count": 0,
                "skipped_valid_count": 0,
                "personalized_llm_count": 0,
                "personalized_fallback_count": 0,
            }
            rows = conn.execute(
                f"""
                SELECT {col_sql}
                FROM campaign_recipients
                WHERE campaign_id = ? AND current_step = 0
                ORDER BY id ASC
                """,
                (cid,),
            ).fetchall()
            for rr in rows:
                rdict = as_dict(rr)
                extra = _extract_extra_dict(rdict)
                raw_lang = str(extra.get("language") or "").strip().lower()
                copy_prof_extra = str(extra.get("copy_profile") or "").strip()
                if raw_lang in ("en", "ru"):
                    language = raw_lang
                elif copy_prof_extra.lower().endswith("_ru"):
                    language = "ru"
                else:
                    language = camp_lang

                existing_step1 = str(rdict.get("step1_text") or "")
                if only_invalid:
                    ok_existing, reason_existing, _ = _validate_llm_personalized_step1(
                        existing_step1, expected_language=language
                    )
                    if ok_existing and reason_existing == "" and existing_step1.strip():
                        skipped_valid_count += 1
                        per_campaign_counts[str(cid)]["skipped_valid_count"] += 1
                        continue

                buyer_type = str(extra.get("buyer_type") or "").strip()
                if not buyer_type:
                    cp_hint = (
                        copy_prof_extra or str(camp.get("copy_profile") or "")
                    ).strip().lower()
                    buyer_type = "agency" if "agency" in cp_hint else "buyer"
                tier = str(extra.get("tier") or "tier2_mass").strip() or "tier2_mass"
                copy_profile = copy_prof_extra or _select_copy_profile(
                    buyer_type, language
                )

                live_tg_bio = strip_broken_placeholders(extra.get("live_tg_bio"))
                live_tg_name = strip_broken_placeholders(extra.get("live_tg_name"))
                live_site_title = strip_broken_placeholders(extra.get("live_site_title"))
                live_site_desc = strip_broken_placeholders(
                    extra.get("live_site_description")
                )
                product_desc = strip_broken_placeholders(
                    extra.get("product_desc") or extra.get("what_they_do")
                )
                bio = live_tg_bio or strip_broken_placeholders(extra.get("bio"))

                items.append(
                    {
                        "recipient_id": int(rdict["id"]),
                        "campaign_id": cid,
                        "campaign_name": cname,
                        "bucket": str(extra.get("reengage_bucket") or "never_sent_candidate"),
                        "username": _clean_field(rdict.get("username")),
                        "name": strip_broken_placeholders(rdict.get("name")),
                        "company": strip_broken_placeholders(rdict.get("company")),
                        "website": _clean_field(rdict.get("website")),
                        "category": strip_broken_placeholders(rdict.get("category")),
                        "their_angle": strip_broken_placeholders(rdict.get("their_angle")),
                        "our_angle": strip_broken_placeholders(rdict.get("our_angle")),
                        "hook": strip_broken_placeholders(rdict.get("hook")),
                        "note": strip_broken_placeholders(rdict.get("note")),
                        "bio": bio,
                        "live_tg_bio": live_tg_bio,
                        "live_tg_name": live_tg_name,
                        "live_site_title": live_site_title,
                        "live_site_description": live_site_desc,
                        "live_site_status": extra.get("live_site_status"),
                        "product_desc": product_desc,
                        "buyer_type": buyer_type,
                        "tier": tier,
                        "copy_profile": copy_profile,
                        "language": language,
                        "step2_text": str(rdict.get("step2_text") or ""),
                        "_existing_step1_text": existing_step1,
                        "_existing_extra": extra,
                    }
                )

        personalized_llm_count = 0
        personalized_fallback_count = 0
        llm_retried_count = 0
        updates: list[dict[str, Any]] = []

        if items:
            llm_results: list[dict[str, Any] | None] = [None] * len(items)
            workers = max(1, int(max_workers))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_to_idx = {
                    pool.submit(
                        _personalize_single_candidate_llm, item, llm_fn=llm_fn
                    ): idx
                    for idx, item in enumerate(items)
                }
                for fut in as_completed(future_to_idx):
                    idx = future_to_idx[fut]
                    llm_results[idx] = fut.result()

            for item, p_res in zip(items, llm_results):
                assert p_res is not None
                if int(p_res.get("attempts") or 1) > 1:
                    llm_retried_count += 1
                cstat = per_campaign_counts[str(item["campaign_id"])]
                cstat["refreshed_count"] += 1

                if p_res["ok"]:
                    step1_text = str(p_res["step1_text"])
                    source_name = "llm"
                    model_used = str(p_res.get("model") or "")
                    fallback_reason = ""
                    personalized_llm_count += 1
                    cstat["personalized_llm_count"] += 1
                else:
                    copy_info = generate_clean_recipient_copy(
                        item,
                        buyer_type=str(item["buyer_type"]),
                        language_override=str(item["language"]),
                    )
                    step1_text = copy_info["step1_text"]
                    source_name = "deterministic_fallback"
                    model_used = ""
                    fallback_reason = str(p_res.get("reason") or "validation_failed")
                    personalized_fallback_count += 1
                    cstat["personalized_fallback_count"] += 1

                item["step1_text"] = step1_text
                item["personalization_source"] = source_name
                item["llm_model"] = model_used
                updates.append(
                    {
                        "step1_text": step1_text,
                        "personalization_source": source_name,
                        "llm_model": model_used,
                        "llm_fallback_reason": fallback_reason,
                    }
                )

            with locked_conn(conn):
                now_ts = utc_now()
                for item, upd in zip(items, updates):
                    new_extra = dict(item["_existing_extra"])
                    new_extra["personalization_source"] = upd["personalization_source"]
                    if upd["llm_model"]:
                        new_extra["llm_model"] = upd["llm_model"]
                    else:
                        new_extra.pop("llm_model", None)
                    if upd["llm_fallback_reason"]:
                        new_extra["llm_fallback_reason"] = upd["llm_fallback_reason"]
                    else:
                        new_extra.pop("llm_fallback_reason", None)
                    conn.execute(
                        """
                        UPDATE campaign_recipients
                        SET step1_text = ?, extra_json = ?, updated_at = ?
                        WHERE id = ? AND campaign_id = ? AND current_step = 0
                        """,
                        (
                            upd["step1_text"],
                            json.dumps(new_extra, ensure_ascii=False),
                            now_ts,
                            int(item["recipient_id"]),
                            int(item["campaign_id"]),
                        ),
                    )
                conn.commit()
    finally:
        conn.close()

    sample_previews = _select_preview_samples(items, limit=10)
    report: dict[str, Any] = {
        "mode": "refresh_paused_copy",
        "only_invalid": bool(only_invalid),
        "generated_at": utc_now(),
        "db_path": str(eff_db_path),
        "refreshed_count": len(items),
        "skipped_valid_count": skipped_valid_count,
        "personalized_llm_count": personalized_llm_count,
        "personalized_fallback_count": personalized_fallback_count,
        "retried_count": llm_retried_count,
        "per_campaign": per_campaign_counts,
        "skipped_non_paused_campaigns": skipped_non_paused,
        "sample_previews": sample_previews,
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
    mode_group.add_argument(
        "--refresh-paused-copy",
        action="store_true",
        help="Re-personalize Step 1 copy via LLM for paused EN/RU re-engagement campaigns (current_step=0 only)",
    )
    parser.add_argument(
        "--only-invalid",
        action="store_true",
        help="With --refresh-paused-copy: skip rows whose existing step1_text passes _validate_llm_personalized_step1",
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
    parser.add_argument(
        "--verify-live",
        action="store_true",
        help="Verify TG handles via t.me and commercial websites via HTTP GET in parallel",
    )
    parser.add_argument(
        "--personalize-llm",
        action="store_true",
        help="Generate deeply personalized Step 1 outreach messages via LLM with strict validation & fallback",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _build_arg_parser().parse_args(argv)
    if args.refresh_paused_copy:
        _load_dotenv_if_needed()
        report = refresh_paused_reengage_copy(
            db_path=args.db or DEFAULT_DB,
            report_out=args.report_out,
            only_invalid=bool(args.only_invalid),
        )
        summary = {
            "mode": report["mode"],
            "only_invalid": report["only_invalid"],
            "refreshed_count": report["refreshed_count"],
            "skipped_valid_count": report["skipped_valid_count"],
            "personalized_llm_count": report["personalized_llm_count"],
            "personalized_fallback_count": report["personalized_fallback_count"],
            "retried_count": report["retried_count"],
            "per_campaign": report["per_campaign"],
            "skipped_non_paused_campaigns": report["skipped_non_paused_campaigns"],
            "preview_count": len(report["sample_previews"]),
            "report_out": str(args.report_out) if args.report_out else None,
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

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
        verify_live=bool(args.verify_live),
        personalize_llm=bool(args.personalize_llm),
    )
    summary = {
        "mode": report["mode"],
        "skipped_ofm_campaigns": report["skipped_ofm_campaigns"],
        "bucket_totals": report["bucket_totals"],
        "qualified_breakdown": report["qualified_breakdown"],
        "rejection_reasons": report["rejection_reasons"],
        "anti_noise_counters": report["anti_noise_counters"],
        "rejected_invalid_username": report["rejected_invalid_username"],
        "wa_only_skipped_tg": report["wa_only_skipped_tg"],
        "live_verification": report["live_verification"],
        "llm_personalization": report["llm_personalization"],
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
