#!/usr/bin/env python3
"""Mac-only daily read-only sync for Timofei's personal Telegram groups (`tim.session`).

Security & Safety Invariants:
- `tim.session` NEVER leaves macOS (live CLI refuses non-darwin or CRMTG_VPS_RUNTIME=1).
- Strictly READ-ONLY on Telethon: 0 outgoing messages, 0 DMs (`d.is_user` skipped),
  0 pure broadcast channels (`broadcast and not megagroup`).
- No 400-message ceiling: `--msg-limit 0` (default) iterates all messages within
  `days_back` (90d VIP / 30d Open) or newer than saved `min_id` cursor.
- Immediate fail-safe stop on `FloodWaitError > 60s` or `AuthKeyDuplicatedError`,
  persisting profile cache, completed cursors, collected JSONL, and summary JSON.
- Optional `--push-prod` sends ONLY new `icp_match=True` leads with `@username`
  to `softugc-v2` into `Whales EN — TG` / `Whales RU — TG` via `ingest_discovered_leads`
  with 0 automatic message sends.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import html
from html.parser import HTMLParser
import http.client
import inspect
import json
import logging
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import time
from typing import Any, Callable, Literal, Mapping
import urllib.error
import urllib.request
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telethon import TelegramClient
from telethon.errors import (
    AuthKeyDuplicatedError,
    ChatAdminRequiredError,
    FloodWaitError,
    RPCError,
)
from telethon.tl.functions.users import GetFullUserRequest

from leadgen.crm_mcp_push import push_leads_via_mcp
from leadgen.followup_agent import clean_product_name
from leadgen.language_router import (
    CAMPAIGN_WHALES_EN_TG,
    CAMPAIGN_WHALES_RU_TG,
    detect_lead_language,
)
from leadgen.outreach_copy import (
    _LEGACY_BRAND_RE,
    _REVSHARE_CPA_RE,
    build_outreach_sequence,
    check_copy_language,
    sanitize_copy_text,
)
from leadgen.relay_route import chat_with_model
from leadgen.supply_side import (
    NON_BUYER_ROLES,
    _clean_domain_brand,
    is_invalid_product_name,
    is_platform_or_social_url,
    pick_best_product_url,
)
from leadgen.tg_enrich_leads import is_spam_shill
from leadgen.tg_scrape_posters import (
    AI_APP_SIGNAL_RE,
    ECOM_SIGNAL_RE,
    HYBRID_MEMBERS_COOLDOWN_SEC,
    _MARKETING_AGENCY_RE,
    PRODUCT_BUYER_SIGNAL_RE,
    _SOLO_OR_EXPLICIT_NON_CLIENT_AGENCY_RE,
    _TRADER_COMMERCIAL_OVERRIDE_RE,
    WEB3_ALIVE_SIGNAL_RE,
    categorize,
    classify_tier,
    detect_buyer_type,
    extract_links,
    extract_product_links,
    fetch_personal_channel_context,
    has_buyer_intent,
    is_hard_dropped_profile,
    is_match,
    score_tg_profile_signals,
)

logger = logging.getLogger("tim_session_daily_sync")

DEFAULT_SESSION_PATH = str(Path("~/.claude/skill-telegram/tim.session").expanduser())
DEFAULT_STATE_DIR = Path(
    os.environ.get("LEADGEN_STATE_DIR") or (ROOT / "data" / "leadgen_state")
)
DEFAULT_CURSORS_FILE = DEFAULT_STATE_DIR / "tim_sync_cursors.json"
DEFAULT_PROFILE_CACHE_FILE = DEFAULT_STATE_DIR / "tim_profile_cache.json"
DEFAULT_LEADS_OUT = DEFAULT_STATE_DIR / "tim_sync_leads.jsonl"
DEFAULT_SUMMARY_OUT = DEFAULT_STATE_DIR / "tim_sync_summary.json"
DEFAULT_PUSHED_FILE = DEFAULT_STATE_DIR / "tim_sync_pushed_ids.json"

DEFAULT_DELAY_SEC = 0.40
MIN_LIVE_DELAY_SEC = 0.35
DEFAULT_PROFILE_CACHE_TTL_SEC = 7 * 86400
DEFAULT_VIP_DAYS_BACK = 90
DEFAULT_OPEN_DAYS_BACK = 30
DEFAULT_HYBRID_MEMBER_LIMIT = 500
DEFAULT_SSH_HOST = "softugc-v2"

CLUSTERS: list[dict[str, Any]] = [
    {
        "cluster_id": 1,
        "cluster_name": "Cluster 1: CMO (VIP)",
        "tier_group": "VIP",
        "days_back": 90,
        "targets": [
            {
                "label": "CMO Chat",
                "match_titles": ["cmo chat"],
                "match_usernames": [],
                "mode": "posters",
            },
            {
                "label": "@CMO SEO",
                "match_titles": ["@cmo seo", "cmo seo"],
                "match_usernames": ["cmoseo", "cmo_seo"],
                "mode": "hybrid",
            },
        ],
    },
    {
        "cluster_id": 2,
        "cluster_name": "Cluster 2: Solo Founders (VIP)",
        "tier_group": "VIP",
        "days_back": 90,
        "targets": [
            {
                "label": "Solo Founders - sponsored by creem.io",
                "match_titles": ["solo founders"],
                "match_usernames": [],
                "mode": "posters",
            },
        ],
    },
    {
        "cluster_id": 3,
        "cluster_name": "Cluster 3: Agentic & Claude Code",
        "tier_group": "Open",
        "days_back": 30,
        "targets": [
            {
                "label": "Agentic Engineering Club",
                "match_titles": ["agentic engineering club"],
                "match_usernames": [],
                "mode": "posters",
            },
            {
                "label": "Claude Code Lovers",
                "match_titles": ["claude code lovers"],
                "match_usernames": [],
                "mode": "hybrid",
            },
        ],
    },
    {
        "cluster_id": 4,
        "cluster_name": "Cluster 4: Traffic & Affiliate",
        "tier_group": "Open",
        "days_back": 30,
        "targets": [
            {
                "label": "0xROAS (@zeroxroas)",
                "match_titles": ["0xroas"],
                "match_usernames": ["zeroxroas"],
                "mode": "posters",
            },
            {
                "label": "Синдикат Байера (@sindikatbuyera)",
                "match_titles": ["синдикат байера"],
                "match_usernames": ["sindikatbuyera"],
                "mode": "posters",
            },
            {
                "label": "Affiliate Serbia (@affiliateserbia)",
                "match_titles": ["affiliate serbia"],
                "match_usernames": ["affiliateserbia"],
                "mode": "posters",
            },
        ],
    },
    {
        "cluster_id": 5,
        "cluster_name": "Cluster 5: LVN AI Avatars",
        "tier_group": "Open",
        "days_back": 30,
        "targets": [
            {
                "label": "LVN AI Avatars",
                "match_titles": ["lvn ai avatars"],
                "match_usernames": [],
                "mode": "posters",
            },
        ],
    },
    {
        "cluster_id": 6,
        "cluster_name": "Cluster 6: Relocation Founders (ES / RS)",
        "tier_group": "Open",
        "days_back": 30,
        "targets": [
            {
                "label": "Стартап виза Испания (@startup_visa_spain)",
                "match_titles": ["стартап виза испания"],
                "match_usernames": ["startup_visa_spain"],
                "mode": "hybrid",
            },
            {
                "label": "Mishin.Club Сербия (@mishin_club_serbia)",
                "match_titles": ["mishin.club сербия"],
                "match_usernames": ["mishin_club_serbia"],
                "mode": "posters",
            },
        ],
    },
    {
        "cluster_id": 7,
        "cluster_name": "Cluster 7: Lynette / Genboxphone",
        "tier_group": "Open",
        "days_back": 30,
        "targets": [
            {
                "label": "Lynette.genboxphone",
                "match_titles": ["lynette", "genboxphone"],
                "match_usernames": [],
                "mode": "posters",
            },
        ],
    },
]

HARD_DROP_KEYS = [
    "ofm_va",
    "freebie_freelancer",
    "revshare_cpa_only",
    "solo_freelancer",
    "non_commercial_dev",
    "ofm",
    "crypto_retail",
    "job_seeker",
    "support",
    "direct_competitor",
    "relocation_consulting_offline",
    "farm_infra_vendor",
    "free_pet_project",
    "solo_consultant_course",
    "spam_shill",
    "empty_no_signal",
    "non_lpr_role",
    "github_only_pet_project",
    "empty_no_product_no_intent",
    "non_client_agency",
    "rejected_dead_site",
]

TG_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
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
_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
_RU_DOMAIN_SUFFIXES: tuple[str, ...] = (".ru", ".su", ".рф", ".by", ".kz", ".xn--p1ai")

_LPR_DECISION_MAKER_RE = re.compile(
    r"(?:\b(?:"
    r"founder\w*|co[- ]?founder\w*|cofounder\w*|ceo|cmo|coo|cpo|cro|"
    r"(?<!product\s)(?<!project\s)owner|"
    r"managing\s+partner|general\s+partner|partner\s+at|"
    r"vp\s+(?:of\s+)?(?:growth|marketing|sales|product|revenue)|"
    r"head\s+of\b|\bdirector\b|"
    r"основател\w*|соосновател\w*|владелец\w*|собственник\w*|гендиректор\w*|директор\w*|"
    r"руководител\w*|фаундер\w*|сео|цмо"
    r")\b)",
    re.IGNORECASE,
)
_HIRING_ROLE_PHRASE_RE = re.compile(
    r"\b(?:hiring|looking\s+for|seeking|need|recruiting|ищем|нужен|нужна|нужны|требуется)\s+"
    r"(?:a\s+|an\s+|senior\s+|middle\s+|junior\s+|lead\s+)?"
    r"(?:[a-zа-яё\-/]+\s+){0,2}"
    r"(?:pm|prodlead|product\s+manager|project\s+manager|full[\s-]*stack|developer|engineer|designer|analyst|"
    r"разработчик\w*|программист\w*|дизайнер\w*|аналитик\w*)\b",
    re.IGNORECASE,
)
_NON_LPR_EXECUTION_ROLE_RE = re.compile(
    r"(?:"
    r"(?<!dm/)(?<!\d\s)(?<!\d)(?<!to\s)(?<!in\s)(?<!via\s)\bpm\b(?!\s+(?:me|for|open|to|if|us|please|pls|anytime)\b)(?!\.me\b)"
    r"|\b(?:p\.m\.|prodlead|prod\s+lead|product\s+lead|product\s+manager|project\s+manager|"
    r"program\s+manager|delivery\s+manager|scrum\s+master|product\s+owner|"
    r"full[\s-]*stack(?:\s+(?:dev|developer|engineer))?|fullstack|"
    r"(?:(?:software|web|backend|frontend|front[\s-]*end|back[\s-]*end|mobile|ios|android|ml|ai|blockchain|solidity|rust|python|go|java|js|ts|react|node)\s+)*"
    r"(?:developer|engineer|programmer|coder)|"
    r"dev\b|swe|sde|devops|sre|qa\b|qa\s+engineer|tester|"
    r"(?:(?:ui/ux|ux/ui|ui|ux|product|graphic|motion|web|3d|brand|visual)\s+)*designer|"
    r"(?:(?:data|business|product|bi|financial|system|marketing|growth|web)\s+)*analyst|"
    r"copywriter|illustrator|animator|video\s+editor|smm\s+manager|community\s+manager)\b"
    r"|\b(?:продакт[\s-]*(?:менеджер\w*|лид\w*)|проджект[\s-]*менеджер\w*|проект[\s-]*менеджер\w*|"
    r"продюсер\s+продукта|фулл[\s-]*стек|фулстек|"
    r"разработчик\w*|программист\w*|кодер\w*|верстальщик\w*|тестировщик\w*|"
    r"дизайнер\w*|аналитик\w*|копирайтер\w*|контент[\s-]*менеджер\w*)\b"
    r")",
    re.IGNORECASE,
)
_GITHUB_OR_PET_RE = re.compile(
    r"(?:(?:https?://)?(?:gist\.)?github\.com/[^\s]+|"
    r"(?:https?://)?[a-z0-9-]+\.github\.io\b[^\s]*|"
    r"(?:https?://)?gitlab\.com/[^\s]+|"
    r"\b(?:pet[\s-]*project|пет[\s-]*проект|hobby[\s-]*project|side[\s-]*project)\b)",
    re.IGNORECASE,
)
_CONCRETE_PRODUCT_OR_NICHE_RE = re.compile(
    r"(?:\b(?:"
    r"saas|b2b|b2c|d2c|dtc|ecom|e-com|e-commerce|shopify|wildberries|ozon|wb\b|вб\b|озон|"
    r"mobile\s+app|ios\s+app|android\s+app|web\s+app|ai\s+app|subscription\s+app|consumer\s+app|"
    r"ai[\s-]*agent\w*|agentic|fintech|healthtech|edtech|martech|adtech|proptech|insurtech|legaltech|"
    r"defi|web3|exchange|wallet|protocol|miniapp\w*|mini\s*app\w*|prop\s*trad\w*|igaming|"
    r"mrr|arr|gmv|paid\s+users|signups|roas|cac|ltv|"
    r"our\s+(?:app|product|platform|startup|tool|protocol|exchange|agency|studio|brand|service|store|shop)|"
    r"my\s+(?:app|product|platform|startup|tool|agency|studio|brand|store|shop)|"
    r"building\s+[a-z0-9@]|launched\s+[a-z0-9@]|maker\s+of|creator\s+of|"
    r"приложени\w*|сервис\w*|платформ\w*|продукт\w*|стартап\w*|магазин\w*|бренд\w*|селле[рр]\w*|"
    r"маркетплейс\w*|финтех|нейросет\w*|ии[\s-]*(?:сервис|продукт|агент)|"
    r"агентств\w*|медиаба[йи]\w*|трафик\w*|арбитраж\w*\s+команд\w*"
    r")\b)",
    re.IGNORECASE,
)
_PARKED_OR_DEAD_SITE_RE = re.compile(
    r"(?:"
    r"domain\s+(?:is\s+)?for\s+sale|buy\s+this\s+domain|this\s+domain\s+(?:has\s+)?expired|"
    r"domain\s+expired|домен\s+прода[её]тся|купить\s+домен|срок\s+регистрации\s+домена\s+ист[её]к|"
    r"godaddy|sedoparking|parkingcrew|dan\.com|hugedomains|afternic|bodis\.com|undeveloped\.com|"
    r"parked\s+free|courtesy\s+of\s+godaddy|domain\s+parking"
    r")",
    re.IGNORECASE,
)
_EXPIRED_WORD_RE = re.compile(r"\bexpired\b", re.IGNORECASE)
_VISIBLE_TAG_RE = re.compile(r"<[^>]+>")

_EXTRA_BUSINESS_ALLOW_RE = re.compile(
    r"(?:\b(?:founder\w*|co[- ]?founder\w*|startup\w*|saas|b2b|d2c|dtc|ecom|e-com|e-commerce|"
    r"shopify|wildberries|ozon|маркетплейс\w*|предпринимател\w*|бизнес\w*|стартап\w*|фаундер\w*|"
    r"cmo|ceo|маркетинг\w*|marketing|growth|performance|mediabuy\w*|медиаба[йе]р\w*|"
    r"трафик\w*|traffic|ugc|ai|ии|нейросет\w*|agentic|claude|openai|llm|"
    r"venture|инвестиц\w*|инвестор\w*|релокац\w*)\b)",
    re.IGNORECASE,
)

_EXTRA_BUSINESS_EXCLUDE_RE = re.compile(
    r"(?:"
    r"\b(?:onlyfans|ofm|fanvue|fansly|escort|webcam|nsfw|18\+)\b|онлифанс|офм"
    r"|(?:крипто[\s-]*сигнал|trading\s+signals?|crypto\s+signals?|сигнал\w*\s+фьюч|памп\w*|pump|"
    r"p2p[\s-]*(?:связк|арбитраж|обмен)|казино|casino|betting|ставки|airdrop|аирдроп|тапалк\w*|hamster)"
    r"|(?:флуд\w*|оффтоп|off[- ]?topic|болталк\w*|мем[ыа]?|memes?|знакомств\w*|барахолк\w*|авито|"
    r"сосед[ией]|подъезд|мамочк\w*|слив\w*|складчин\w*|халява|подработк\w*|"
    r"roblox|minecraft|dota|csgo|cs2|gta\s*rp)"
    r"|(?:softugc\s+team|internal\s+crm|рабочий\s+чат)"
    r")",
    re.IGNORECASE,
)


class FatalTelegramStop(Exception):
    """Raised when AuthKeyDuplicatedError or FloodWaitError > 60s requires immediate stop."""

    def __init__(self, status: str, reason: str, flood_seconds: int = 0) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.flood_seconds = flood_seconds


class GuardedChannelClientProxy:
    """Wraps Telethon client for `fetch_personal_channel_context` with delay & fatal error propagation."""

    def __init__(self, client: Any, delay_sec: float = DEFAULT_DELAY_SEC) -> None:
        self._client = client
        self._delay = max(0.0, float(delay_sec))
        self.fatal_error: FatalTelegramStop | None = None

    async def _handle_flood(self, fw: FloodWaitError, ctx: str) -> None:
        if int(getattr(fw, "seconds", 0) or 0) > 60:
            self.fatal_error = FatalTelegramStop(
                "stopped_on_floodwait",
                f"{ctx}: FloodWaitError {fw.seconds}s (> 60s)",
                flood_seconds=int(fw.seconds),
            )
            raise fw
        wait = min(int(fw.seconds) + 1, 61)
        logger.warning("%s: short FloodWait %ds -> sleeping %ds", ctx, fw.seconds, wait)
        await asyncio.sleep(wait)

    async def get_entity(self, *args: Any, **kwargs: Any) -> Any:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        try:
            return await self._client.get_entity(*args, **kwargs)
        except AuthKeyDuplicatedError as exc:
            self.fatal_error = FatalTelegramStop("stopped_on_auth_error", str(exc))
            raise
        except FloodWaitError as fw:
            await self._handle_flood(fw, "personal_channel.get_entity")
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            return await self._client.get_entity(*args, **kwargs)

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        try:
            return await self._client(*args, **kwargs)
        except AuthKeyDuplicatedError as exc:
            self.fatal_error = FatalTelegramStop("stopped_on_auth_error", str(exc))
            raise
        except FloodWaitError as fw:
            await self._handle_flood(fw, "personal_channel.call")
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            return await self._client(*args, **kwargs)

    async def get_messages(self, *args: Any, **kwargs: Any) -> Any:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        try:
            return await self._client.get_messages(*args, **kwargs)
        except AuthKeyDuplicatedError as exc:
            self.fatal_error = FatalTelegramStop("stopped_on_auth_error", str(exc))
            raise
        except FloodWaitError as fw:
            await self._handle_flood(fw, "personal_channel.get_messages")
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            return await self._client.get_messages(*args, **kwargs)


def load_dotenv_if_allowed(env_path: Path | None = None) -> None:
    """Load key=value pairs from repo `.env` without overwriting set env vars or violating CRMTG_SKIP_DOTENV."""
    skip_dotenv = False
    try:
        from app.runtime_config import should_skip_dotenv

        skip_dotenv = bool(should_skip_dotenv())
    except ImportError:
        skip_dotenv = (os.environ.get("CRMTG_SKIP_DOTENV") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if skip_dotenv:
        return

    target = env_path or (ROOT / ".env")
    if not target.is_file():
        return
    try:
        for raw_line in target.read_text(encoding="utf-8", errors="ignore").splitlines():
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
            if key and not os.environ.get(key):
                os.environ[key] = val
    except OSError as exc:
        logger.debug("Could not read dotenv file %s: %s", target, exc)


def is_valid_tg_username(username: Any) -> bool:
    clean = str(username or "").strip().lstrip("@")
    if not clean or clean.casefold() in _USERNAME_STUBS:
        return False
    return bool(TG_USERNAME_RE.match(clean))


def _normalize_http_url(raw_url: Any) -> str:
    s = str(raw_url or "").strip().rstrip(".,;:!?)>\"']")
    if not s or s.startswith("@") or any(ch.isspace() for ch in s):
        return ""
    low = s.lower()
    if low in {"n/a", "na", "none", "null", "-", "unknown", "tbd"}:
        return ""
    if re.match(r"^(?:mailto|tel|javascript|data|tg):", low):
        return ""
    if "://" in s and not re.match(r"^https?://", low):
        return ""
    cand = s if "://" in s else f"https://{s}"
    try:
        parsed = urlparse(cand)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "." not in host or host.startswith(".") or host.endswith("."):
        return ""
    return cand


def _url_hostname(raw_url: Any) -> str:
    norm = _normalize_http_url(raw_url)
    if not norm:
        return ""
    try:
        return (urlparse(norm).hostname or "").lower().removeprefix("www.").rstrip(".")
    except ValueError:
        return ""


def _is_github_or_platform_url(raw_url: Any) -> bool:
    norm = _normalize_http_url(raw_url)
    if not norm:
        return True
    host = _url_hostname(norm)
    if not host:
        return True
    if host in {"github.com", "gist.github.com", "github.io", "gitlab.com"}:
        return True
    if host.endswith((".github.io", ".github.com", ".gitlab.com")):
        return True
    return bool(is_platform_or_social_url(norm))


def _extract_commercial_product_links(*sources: Any) -> list[str]:
    out: list[str] = []
    seen_hosts: set[str] = set()
    candidates: list[str] = []

    def _collect(item: Any) -> None:
        if item is None:
            return
        if isinstance(item, str):
            text = item.strip()
            if not text:
                return
            norm_direct = _normalize_http_url(text)
            if norm_direct:
                candidates.append(norm_direct)
            for extracted in extract_product_links(text):
                norm_ex = _normalize_http_url(extracted)
                if norm_ex:
                    candidates.append(norm_ex)
        elif isinstance(item, (list, tuple, set)):
            for sub in item:
                _collect(sub)

    for src in sources:
        _collect(src)

    for cand in candidates:
        if _is_github_or_platform_url(cand):
            continue
        host = _url_hostname(cand)
        if not host or host in seen_hosts:
            continue
        seen_hosts.add(host)
        out.append(cand)
    return out


def strict_anti_noise_reason(record: Mapping[str, Any], sample: str = "") -> str:
    """Return anti-noise rejection key if lead is non-LPR, github-only pet project, or empty/no-intent."""
    bio = str(record.get("bio") or "").strip()
    pc_text = str(record.get("personal_channel") or "").strip()
    effective_bio = "\n".join(p for p in (bio, pc_text) if p).strip()
    eff_sample = (sample or str(record.get("sample") or "")).strip()
    first_name = str(record.get("first_name") or "").strip()
    last_name = str(record.get("last_name") or "").strip()
    name = str(record.get("name") or " ".join(p for p in (first_name, last_name) if p)).strip()
    buyer_type = str(record.get("buyer_type") or "").strip().lower() or detect_buyer_type(
        effective_bio, eff_sample
    )
    role = str(record.get("role") or "").strip() or categorize(effective_bio)

    real_commercial_urls = _extract_commercial_product_links(
        record.get("product_links"),
        record.get("website"),
        record.get("project_url"),
        record.get("site"),
        record.get("url"),
        record.get("live_site_url"),
        bio,
        pc_text,
        eff_sample,
        record.get("links"),
    )

    profile_role_blob = "\n".join(p for p in (name, bio, pc_text) if p).strip()
    cleaned_role_blob = _HIRING_ROLE_PHRASE_RE.sub(" ", profile_role_blob)
    if not _LPR_DECISION_MAKER_RE.search(profile_role_blob):
        if _NON_LPR_EXECUTION_ROLE_RE.search(cleaned_role_blob) or (
            role in {"Dev", "Community", "Creator/KOL"} and buyer_type != "agency"
        ):
            return "non_lpr_role"

    if buyer_type == "agency" and _SOLO_OR_EXPLICIT_NON_CLIENT_AGENCY_RE.search(
        f"{effective_bio}\n{eff_sample}".strip()
    ):
        return "non_client_agency"

    all_links_blob = "\n".join(
        p
        for p in (
            bio,
            pc_text,
            eff_sample,
            str(record.get("website") or ""),
            str(record.get("project_url") or ""),
            str(record.get("site") or ""),
            str(record.get("url") or ""),
            " ".join(str(x) for x in (record.get("links") or [])),
            " ".join(str(x) for x in (record.get("product_links") or [])),
        )
        if p
    )
    if _GITHUB_OR_PET_RE.search(all_links_blob) and not real_commercial_urls:
        return "github_only_pet_project"

    if (
        not real_commercial_urls
        and not has_buyer_intent(eff_sample)
        and buyer_type != "agency"
        and not _MARKETING_AGENCY_RE.search(effective_bio)
    ):
        if not effective_bio or not _CONCRETE_PRODUCT_OR_NICHE_RE.search(effective_bio):
            return "empty_no_product_no_intent"

    return ""


def load_tg_credentials() -> tuple[int, str]:
    """Load TG_API_ID / TG_API_HASH from environment or local macOS dotenv files."""
    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    candidates = [
        str(ROOT / ".env"),
        os.path.expanduser("~/.env"),
        os.path.expanduser("~/.claude/.env"),
        os.path.expanduser("~/.zshrc"),
    ]
    for path in candidates:
        if api_id and api_hash:
            break
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    if s.startswith("export "):
                        s = s[7:].strip()
                    m = re.match(r"^(TG_API_ID|TG_API_HASH)\s*=\s*(.+)$", s)
                    if m:
                        key = m.group(1)
                        val = m.group(2).strip().strip("\"'")
                        if key == "TG_API_ID" and not api_id:
                            api_id = val
                        elif key == "TG_API_HASH" and not api_hash:
                            api_hash = val
        except OSError as exc:
            logger.debug("Could not read credential file %s: %s", path, exc)
    if not api_id or not api_hash:
        raise RuntimeError("TG_API_ID / TG_API_HASH not found in environment or .env files")
    return int(api_id), api_hash


def atomic_write_json(path: str | Path, payload: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def atomic_write_jsonl(path: str | Path, rows: list[dict[str, Any]]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}")
    content = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(p)


def load_json_dict(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        logger.debug("Failed to load JSON dict %s: %s", p, exc)
        return {}


def parse_message_dt(raw_dt: Any) -> datetime | None:
    if isinstance(raw_dt, datetime):
        return raw_dt if raw_dt.tzinfo is not None else raw_dt.replace(tzinfo=timezone.utc)
    if isinstance(raw_dt, (int, float)):
        return datetime.fromtimestamp(float(raw_dt), tz=timezone.utc)
    if isinstance(raw_dt, str) and raw_dt.strip():
        try:
            parsed = datetime.fromisoformat(raw_dt.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError as exc:
            logger.debug("Unparseable message date %r: %s", raw_dt, exc)
    return None


def empty_hard_drop_counts() -> dict[str, int]:
    return {k: 0 for k in HARD_DROP_KEYS}


def normalize_hard_drop_key(raw_reason: str) -> str:
    clean = (raw_reason or "").strip()
    if clean.startswith("hard_drop:"):
        clean = clean[len("hard_drop:"):]
    if clean == "retail_crypto_signals":
        return "crypto_retail"
    return clean or "unknown"


def _is_extra_business_chat(
    title: str,
    username: str,
    participants_count: int | None = None,
) -> bool:
    if participants_count is not None and int(participants_count) < 10:
        return False
    blob = f"{title} {username}".strip()
    if not blob:
        return False
    if _EXTRA_BUSINESS_EXCLUDE_RE.search(blob):
        return False
    return bool(_EXTRA_BUSINESS_ALLOW_RE.search(blob))


def match_dialog_to_target(
    title: str,
    username: str,
    clusters: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    t_low = (title or "").strip().lower()
    u_low = (username or "").strip().lower().lstrip("@")
    for cluster in (clusters or CLUSTERS):
        for target in cluster.get("targets") or ():
            usernames = [str(x).strip().lower().lstrip("@") for x in (target.get("match_usernames") or ())]
            titles = [str(x).strip().lower() for x in (target.get("match_titles") or ())]
            if u_low and u_low in usernames:
                return cluster, target
            if any(sub in t_low for sub in titles):
                return cluster, target
    return None


def select_target_dialogs(
    dialogs: list[Any],
    *,
    include_extra_business: bool = False,
    vip_days_back: int = DEFAULT_VIP_DAYS_BACK,
    open_days_back: int = DEFAULT_OPEN_DAYS_BACK,
    clusters: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Select target group dialogs strictly excluding personal DMs and pure broadcast channels.

    Returns items ordered deterministically by cluster/target definition, followed by
    optional extra business chats when `include_extra_business=True`.
    """
    active_clusters = clusters if clusters is not None else CLUSTERS
    matched_by_label: dict[str, dict[str, Any]] = {}
    matched_dialog_ids: set[int] = set()
    extra_candidates: list[dict[str, Any]] = []

    for d in dialogs:
        if getattr(d, "is_user", False):
            continue
        ent = getattr(d, "entity", d)
        is_broadcast = bool(getattr(ent, "broadcast", False))
        is_megagroup = bool(getattr(ent, "megagroup", False))
        is_channel_flag = bool(getattr(d, "is_channel", False))
        is_group_flag = bool(getattr(d, "is_group", False))
        if is_broadcast and not is_megagroup:
            continue
        if is_channel_flag and not is_group_flag and not is_megagroup:
            continue

        title = str(
            getattr(ent, "title", None)
            or getattr(d, "name", None)
            or getattr(d, "title", None)
            or ""
        ).strip()
        username = str(getattr(ent, "username", None) or "").strip().lstrip("@")
        raw_did = getattr(d, "id", None)
        if raw_did is None:
            raw_did = getattr(ent, "id", 0)
        did = int(raw_did or 0)
        p_count = getattr(ent, "participants_count", None)
        archived = bool(getattr(d, "archived", False))

        hit = match_dialog_to_target(title, username, clusters=active_clusters)
        if hit is not None:
            cluster, target = hit
            lbl = str(target["label"])
            if lbl not in matched_by_label:
                days_back = (
                    int(vip_days_back)
                    if str(cluster.get("tier_group") or "").upper() == "VIP"
                    else int(open_days_back)
                )
                matched_by_label[lbl] = {
                    "cluster": {**cluster, "days_back": days_back},
                    "target": target,
                    "entity": ent,
                    "info": {
                        "id": did,
                        "title": title,
                        "username": username,
                        "target_label": lbl,
                        "participants_count": p_count,
                        "archived": archived,
                        "extra_business": False,
                    },
                }
                if did:
                    matched_dialog_ids.add(did)
            continue

        if include_extra_business and (not did or did not in matched_dialog_ids):
            if _is_extra_business_chat(title, username, p_count):
                if did:
                    matched_dialog_ids.add(did)
                extra_cluster = {
                    "cluster_id": 99,
                    "cluster_name": "Cluster 99: Extra Business (Auto)",
                    "tier_group": "Open",
                    "days_back": int(open_days_back),
                }
                extra_target = {
                    "label": title or (f"@{username}" if username else f"id:{did}"),
                    "mode": "posters",
                }
                extra_candidates.append(
                    {
                        "cluster": extra_cluster,
                        "target": extra_target,
                        "entity": ent,
                        "info": {
                            "id": did,
                            "title": title,
                            "username": username,
                            "target_label": extra_target["label"],
                            "participants_count": p_count,
                            "archived": archived,
                            "extra_business": True,
                        },
                    }
                )

    ordered: list[dict[str, Any]] = []
    for cluster in active_clusters:
        for target in cluster.get("targets") or ():
            entry = matched_by_label.get(str(target["label"]))
            if entry is not None:
                ordered.append(entry)
    ordered.extend(extra_candidates)
    return ordered


def evaluate_profile(
    profile: dict[str, Any],
    sample: str,
    *,
    cluster: dict[str, Any],
    group_info: dict[str, Any],
) -> dict[str, Any]:
    """Run calibrated `tg_scrape_posters` qualification pipeline on one user + sample."""
    bio = str(profile.get("bio") or "")
    pc_text = str(profile.get("personal_channel") or "")
    effective_bio = "\n".join(p.strip() for p in (bio, pc_text) if p and p.strip())
    first_name = str(profile.get("first_name") or "")
    last_name = str(profile.get("last_name") or "")
    name = " ".join(p for p in (first_name, last_name) if p).strip()
    username = profile.get("username")
    snippet = (sample or "").strip()

    role_with_pc = categorize(effective_bio)
    role_no_pc = categorize(bio)

    spam_shill = is_spam_shill(
        {"name": name, "username": username, "bio": effective_bio, "sample": snippet}
    )
    hard_dropped, hard_drop_reason = is_hard_dropped_profile(bio, snippet, pc_text)

    buyer_type = detect_buyer_type(effective_bio, snippet)
    intent_priority = "high" if has_buyer_intent(snippet) else "normal"
    product_links = _extract_commercial_product_links(effective_bio, snippet)

    if spam_shill:
        icp_matched = False
        normalized_drop = "spam_shill"
        hard_drop_reason = "hard_drop:spam_shill"
        hard_dropped = True
    elif hard_dropped:
        icp_matched = False
        normalized_drop = normalize_hard_drop_key(hard_drop_reason)
    else:
        icp_matched = bool(
            is_match(
                bio,
                role_with_pc,
                snippet,
                personal_channel_text=pc_text,
                allow_marketing_agencies=True,
            )
        )
        normalized_drop = ""
        if not icp_matched and not effective_bio.strip():
            normalized_drop = "empty_no_signal"
            hard_drop_reason = "hard_drop:empty_no_signal"
            hard_dropped = True
        elif icp_matched:
            anti_noise_key = strict_anti_noise_reason(
                {
                    "name": name,
                    "first_name": first_name,
                    "last_name": last_name,
                    "bio": bio,
                    "personal_channel": pc_text,
                    "sample": snippet,
                    "role": role_with_pc,
                    "buyer_type": buyer_type,
                    "product_links": product_links,
                    "links": extract_links(effective_bio) or extract_links(snippet),
                },
                sample=snippet,
            )
            if anti_noise_key:
                icp_matched = False
                normalized_drop = anti_noise_key
                hard_drop_reason = f"hard_drop:{anti_noise_key}"
                hard_dropped = True

    icp_without_pc = False
    if icp_matched and pc_text.strip() and not bio.strip():
        icp_without_pc = bool(
            is_match(
                bio,
                role_no_pc,
                snippet,
                personal_channel_text="",
                allow_marketing_agencies=True,
            )
        )
    pc_rescued = bool(icp_matched and not bio.strip() and pc_text.strip() and not icp_without_pc)

    profile_signals = score_tg_profile_signals(
        first_name=first_name,
        last_name=last_name,
        bio=bio,
        premium=bool(profile.get("premium", False)),
    )
    tier = classify_tier(
        bio,
        role_with_pc,
        snippet,
        buyer_type=buyer_type,
        intent_priority=intent_priority,
        personal_channel_text=pc_text,
        profile_quality_score=int(profile_signals["profile_quality_score"]),
    )

    non_icp_reason = ""
    if not icp_matched:
        combined_text = f"{effective_bio}\n{snippet}".strip()
        trader_override = (
            role_with_pc == "Trader" and bool(_TRADER_COMMERCIAL_OVERRIDE_RE.search(combined_text))
        )
        if hard_drop_reason:
            non_icp_reason = hard_drop_reason
        elif (
            role_with_pc in {"Investor", "Community", "Creator/KOL", "Dev", "Trader"}
            and buyer_type != "agency"
            and not trader_override
        ):
            non_icp_reason = f"role_filtered:{role_with_pc}"
        else:
            non_icp_reason = "insufficient_buyer_signal"

    filter_verdict = "passed" if icp_matched else (non_icp_reason or "rejected")

    return {
        "source": "tg_groups",
        "lead_source": "tg_groups",
        "cluster_id": cluster["cluster_id"],
        "cluster_name": cluster["cluster_name"],
        "tier_group": cluster["tier_group"],
        "group": group_info["title"],
        "group_label": group_info["target_label"],
        "group_username": group_info["username"] or None,
        "group_id": group_info["id"],
        "id": int(profile["id"]),
        "username": username,
        "first_name": first_name,
        "last_name": last_name,
        "name": name,
        "bio": bio,
        "personal_channel": pc_text,
        "personal_channel_rescued": pc_rescued,
        "sample": snippet,
        "links": extract_links(effective_bio) or extract_links(snippet),
        "product_links": product_links,
        "filter_verdict": filter_verdict,
        "role": role_with_pc,
        "buyer_type": buyer_type,
        "tier": tier,
        "intent_priority": intent_priority,
        "hard_dropped": hard_dropped,
        "hard_drop_reason": hard_drop_reason,
        "normalized_drop_reason": normalized_drop,
        "icp_match": icp_matched,
        "non_icp_reason": non_icp_reason,
        "verified": bool(profile.get("verified", False)),
        "premium": bool(profile.get("premium", False)),
        "profile_green_flags": profile_signals["profile_green_flags"],
        "profile_quality_score": profile_signals["profile_quality_score"],
        "avatar_visual_check_note": profile_signals["avatar_visual_check_note"],
    }


def choose_better_lead_record(existing: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Keep the stronger representation when deduplicating a user across multiple groups."""

    def rank(rec: dict[str, Any]) -> tuple[int, int, int, int, int]:
        return (
            1 if rec.get("icp_match") else 0,
            1 if rec.get("intent_priority") == "high" else 0,
            1 if rec.get("tier") == "tier1_whale" else 0,
            1 if (rec.get("sample") or "").strip() else 0,
            int(rec.get("profile_quality_score") or 0),
        )

    winner = candidate if rank(candidate) > rank(existing) else existing
    loser = existing if winner is candidate else candidate
    seen_list = list(existing.get("groups_seen") or [])
    new_entry = {
        "cluster_id": candidate.get("cluster_id"),
        "cluster_name": candidate.get("cluster_name"),
        "group": candidate.get("group") or "",
        "sample": candidate.get("sample") or "",
        "icp_match": bool(candidate.get("icp_match")),
    }
    if not any(item.get("group") == new_entry["group"] for item in seen_list):
        seen_list.append(new_entry)
    merged = dict(winner)
    merged["groups_seen"] = seen_list
    if not merged.get("sample") and loser.get("sample"):
        merged["sample"] = loser["sample"]
    for preserve_key in ("product_links", "personal_channel", "bio", "group"):
        if not merged.get(preserve_key) and loser.get(preserve_key):
            merged[preserve_key] = loser[preserve_key]
    return merged


def compute_metrics_from_records(records: list[dict[str, Any]], bots_skipped: int) -> dict[str, Any]:
    breakdown = empty_hard_drop_counts()
    hard_dropped_total = 0
    other_non_icp = 0
    pc_fetched = 0
    pc_rescued = 0
    icp_matched = 0
    tier1_whale = 0
    tier2_mass = 0
    agency = 0
    intent_high = 0

    for rec in records:
        if (rec.get("personal_channel") or "").strip() and not (rec.get("bio") or "").strip():
            pc_fetched += 1
        if rec.get("personal_channel_rescued"):
            pc_rescued += 1
        if rec.get("icp_match"):
            icp_matched += 1
            if rec.get("tier") == "tier1_whale":
                tier1_whale += 1
            else:
                tier2_mass += 1
            if rec.get("buyer_type") == "agency":
                agency += 1
            if rec.get("intent_priority") == "high":
                intent_high += 1
        else:
            norm = rec.get("normalized_drop_reason") or ""
            if norm:
                hard_dropped_total += 1
                breakdown[norm] = breakdown.get(norm, 0) + 1
            else:
                other_non_icp += 1

    return {
        "unique_senders": len(records) + bots_skipped,
        "bots_or_deleted_skipped": bots_skipped,
        "analyzed_humans": len(records),
        "hard_dropped": hard_dropped_total,
        "hard_drop_breakdown": breakdown,
        "other_non_icp": other_non_icp,
        "personal_channel_fetched": pc_fetched,
        "personal_channel_rescued": pc_rescued,
        "icp_matched": icp_matched,
        "tier1_whale": tier1_whale,
        "tier2_mass": tier2_mass,
        "agency": agency,
        "intent_high": intent_high,
    }


def _read_cursor_min_id(cursors: dict[str, Any], group_key: str, fallback_label: str) -> int:
    for key in (group_key, fallback_label):
        val = cursors.get(key)
        if isinstance(val, dict):
            val = val.get("last_msg_id") or val.get("min_id") or 0
        if val not in (None, ""):
            try:
                return max(0, int(val))
            except (TypeError, ValueError) as exc:
                logger.debug("Invalid cursor value for %s (%r): %s", key, val, exc)
    return 0


async def fetch_profile_with_cache(
    client: Any,
    sid: int,
    user_hint: Any,
    profile_cache: dict[str, Any],
    *,
    delay_sec: float = DEFAULT_DELAY_SEC,
    cache_ttl_sec: int = DEFAULT_PROFILE_CACHE_TTL_SEC,
) -> dict[str, Any] | None:
    cache_key = str(sid)
    cached = profile_cache.get(cache_key)
    if isinstance(cached, dict) and isinstance(cached.get("profile"), dict):
        cp = cached["profile"]
        fetched_at = cached.get("fetched_at")
        is_fresh = True
        if fetched_at is not None:
            try:
                is_fresh = (time.time() - float(fetched_at)) < max(60, int(cache_ttl_sec))
            except (TypeError, ValueError) as exc:
                logger.debug("Invalid fetched_at in profile cache for %s: %s", sid, exc)
                is_fresh = False
        if is_fresh and (
            (cp.get("bio") or "").strip()
            or cp.get("bot")
            or cp.get("deleted")
            or cp.get("pc_checked_v2")
        ):
            return cp

    if delay_sec > 0:
        await asyncio.sleep(delay_sec)
    try:
        full = await client(GetFullUserRequest(sid))
    except AuthKeyDuplicatedError as exc:
        raise FatalTelegramStop("stopped_on_auth_error", str(exc)) from exc
    except FloodWaitError as fw:
        if int(getattr(fw, "seconds", 0) or 0) > 60:
            raise FatalTelegramStop(
                "stopped_on_floodwait",
                f"GetFullUserRequest({sid}): FloodWaitError {fw.seconds}s (> 60s)",
                flood_seconds=int(fw.seconds),
            ) from fw
        wait = min(int(fw.seconds) + 1, 61)
        logger.warning("GetFullUserRequest(%s): FloodWait %ds -> sleep %ds", sid, fw.seconds, wait)
        await asyncio.sleep(wait)
        try:
            full = await client(GetFullUserRequest(sid))
        except AuthKeyDuplicatedError as exc:
            raise FatalTelegramStop("stopped_on_auth_error", str(exc)) from exc
        except FloodWaitError as fw2:
            if int(getattr(fw2, "seconds", 0) or 0) > 60:
                raise FatalTelegramStop(
                    "stopped_on_floodwait",
                    f"GetFullUserRequest({sid}) retry: FloodWaitError {fw2.seconds}s (> 60s)",
                    flood_seconds=int(fw2.seconds),
                ) from fw2
            logger.warning(
                "GetFullUserRequest(%s) retry failed with FloodWait %ds -> skipping",
                sid,
                fw2.seconds,
            )
            return None
        except RPCError as exc:
            logger.debug("GetFullUserRequest(%s) retry RPCError: %s", sid, exc)
            return None
    except RPCError as exc:
        logger.debug("GetFullUserRequest(%s) RPCError: %s", sid, exc)
        return None
    except Exception as exc:
        logger.warning("GetFullUserRequest(%s) unexpected error: %s", sid, exc)
        return None

    user = next((u for u in getattr(full, "users", []) if getattr(u, "id", None) == sid), user_hint)
    if user is None:
        return None

    full_user = getattr(full, "full_user", None)
    raw_bio = getattr(full_user, "about", None) or ""
    personal_chat_id = (
        getattr(full_user, "personal_channel_id", None)
        or getattr(full_user, "personal_chat_id", None)
    )
    personal_channel_txt = ""
    if not raw_bio.strip() and personal_chat_id:
        proxy = GuardedChannelClientProxy(client, delay_sec=delay_sec)
        personal_channel_txt = await fetch_personal_channel_context(proxy, personal_chat_id)
        if proxy.fatal_error is not None:
            raise proxy.fatal_error

    profile = {
        "id": int(sid),
        "username": getattr(user, "username", None),
        "first_name": getattr(user, "first_name", None),
        "last_name": getattr(user, "last_name", None),
        "bio": raw_bio,
        "personal_channel": personal_channel_txt,
        "personal_chat_id": int(personal_chat_id) if personal_chat_id else None,
        "pc_checked_v2": True,
        "bot": bool(getattr(user, "bot", False)),
        "deleted": bool(getattr(user, "deleted", False)),
        "verified": bool(getattr(user, "verified", False)),
        "premium": bool(getattr(user, "premium", False)),
    }
    profile_cache[cache_key] = {
        "fetched_at": time.time(),
        "profile": profile,
    }
    return profile


async def _read_group_messages(
    client: Any,
    entity: Any,
    *,
    min_id: int,
    msg_limit: int,
    cutoff_dt: datetime,
    delay_sec: float,
) -> tuple[list[Any], int]:
    """Read messages via `iter_messages` without a hardcoded 400 cap."""
    iter_limit = int(msg_limit) if int(msg_limit) > 0 else None

    async def _run_once() -> tuple[list[Any], int]:
        fetched: list[Any] = []
        raw_count = 0
        max_id = int(min_id or 0)
        prev_mid: int | None = None
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        async for msg in client.iter_messages(entity, min_id=int(min_id or 0), limit=iter_limit):
            raw_count += 1
            mid = int(getattr(msg, "id", 0) or 0)
            if mid > max_id:
                max_id = mid
            if min_id > 0 and mid > 0 and mid <= min_id:
                if prev_mid is not None and mid < prev_mid:
                    break
                prev_mid = mid
                if iter_limit is not None and raw_count >= iter_limit:
                    break
                continue
            m_dt = parse_message_dt(getattr(msg, "date", None))
            is_descending = prev_mid is not None and mid > 0 and mid < prev_mid
            if mid > 0:
                prev_mid = mid
            if m_dt is not None and m_dt < cutoff_dt:
                if is_descending:
                    break
                if iter_limit is not None and raw_count >= iter_limit:
                    break
                continue
            fetched.append(msg)
            if iter_limit is not None and raw_count >= iter_limit:
                break
        return fetched, max_id

    try:
        return await _run_once()
    except AuthKeyDuplicatedError as exc:
        raise FatalTelegramStop("stopped_on_auth_error", str(exc)) from exc
    except FloodWaitError as fw:
        if int(getattr(fw, "seconds", 0) or 0) > 60:
            raise FatalTelegramStop(
                "stopped_on_floodwait",
                f"iter_messages: FloodWaitError {fw.seconds}s (> 60s)",
                flood_seconds=int(fw.seconds),
            ) from fw
        wait = min(int(fw.seconds) + 1, 61)
        logger.warning("iter_messages FloodWait %ds -> sleep %ds", fw.seconds, wait)
        await asyncio.sleep(wait)
        try:
            return await _run_once()
        except AuthKeyDuplicatedError as exc2:
            raise FatalTelegramStop("stopped_on_auth_error", str(exc2)) from exc2
        except FloodWaitError as fw2:
            if int(getattr(fw2, "seconds", 0) or 0) > 60:
                raise FatalTelegramStop(
                    "stopped_on_floodwait",
                    f"iter_messages retry: FloodWaitError {fw2.seconds}s (> 60s)",
                    flood_seconds=int(fw2.seconds),
                ) from fw2
            raise


async def collect_tim_groups(
    client: Any,
    *,
    cursors: dict[str, Any] | None = None,
    profile_cache: dict[str, Any] | None = None,
    cursors_file: str | Path | None = None,
    profile_cache_file: str | Path | None = None,
    leads_out: str | Path | None = None,
    summary_out: str | Path | None = None,
    msg_limit: int = 0,
    full_window: bool = False,
    vip_days_back: int = DEFAULT_VIP_DAYS_BACK,
    open_days_back: int = DEFAULT_OPEN_DAYS_BACK,
    hybrid_member_limit: int = DEFAULT_HYBRID_MEMBER_LIMIT,
    include_extra_business: bool = False,
    delay_sec: float = DEFAULT_DELAY_SEC,
    enforce_min_delay: bool = True,
    now_utc: datetime | None = None,
    session_label: str = "",
    clusters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read-only collection and qualification across selected Timofei Telegram groups."""
    eff_delay = (
        max(MIN_LIVE_DELAY_SEC, float(delay_sec))
        if enforce_min_delay
        else max(0.0, float(delay_sec))
    )
    eff_cursors: dict[str, Any] = (
        dict(cursors)
        if cursors is not None
        else (load_json_dict(cursors_file) if cursors_file else {})
    )
    eff_cache: dict[str, Any] = (
        dict(profile_cache)
        if profile_cache is not None
        else (load_json_dict(profile_cache_file) if profile_cache_file else {})
    )
    active_clusters = clusters if clusters is not None else CLUSTERS
    ref_now = now_utc or datetime.now(timezone.utc)

    session_status = "ok"
    stop_reason = ""
    flood_wait_seconds = 0
    me_id: int | None = None
    me_username: str | None = None

    selected_entries: list[dict[str, Any]] = []
    group_reports: list[dict[str, Any]] = []
    dedup_records_by_uid: dict[int, dict[str, Any]] = {}
    dedup_bots_by_uid: set[int] = set()
    cluster_records_by_uid: dict[int, dict[int, dict[str, Any]]] = {
        int(c["cluster_id"]): {} for c in active_clusters
    }
    cluster_bots_by_uid: dict[int, set[int]] = {
        int(c["cluster_id"]): set() for c in active_clusters
    }
    if include_extra_business:
        cluster_records_by_uid.setdefault(99, {})
        cluster_bots_by_uid.setdefault(99, set())
    total_group_human_appearances = 0

    try:
        if hasattr(client, "is_user_authorized"):
            if not await client.is_user_authorized():
                raise FatalTelegramStop("stopped_on_auth_error", "Session is not authorized")

        if hasattr(client, "get_me"):
            try:
                me = await client.get_me()
                me_id = getattr(me, "id", None)
                me_username = getattr(me, "username", None)
            except (RPCError, AttributeError) as exc:
                logger.debug("get_me failed: %s", exc)

        dialogs = [d async for d in client.iter_dialogs()]
        selected_entries = select_target_dialogs(
            dialogs,
            include_extra_business=include_extra_business,
            vip_days_back=vip_days_back,
            open_days_back=open_days_back,
            clusters=active_clusters,
        )

        for entry in selected_entries:
            cluster = entry["cluster"]
            target = entry["target"]
            ent = entry["entity"]
            ginfo = entry["info"]
            cid = int(cluster["cluster_id"])
            cluster_records_by_uid.setdefault(cid, {})
            cluster_bots_by_uid.setdefault(cid, set())

            days_back = int(cluster["days_back"])
            cutoff_dt = ref_now - timedelta(days=days_back)
            group_key = str(ginfo["id"] or ginfo["target_label"])
            min_id = 0 if full_window else _read_cursor_min_id(
                eff_cursors, group_key, str(ginfo["target_label"])
            )

            participants: list[Any] = []
            actual_mode = "posters"
            target_mode = str(target.get("mode") or "posters")
            members_ts_key = f"{group_key}__members_ts"
            if target_mode in {"hybrid", "hybrid_if_open"}:
                try:
                    last_members_ts = float(eff_cursors.get(members_ts_key) or 0.0)
                except (TypeError, ValueError) as exc:
                    logger.debug("Invalid members_ts %r: %s", eff_cursors.get(members_ts_key), exc)
                    last_members_ts = 0.0
                cooldown_elapsed = (time.time() - last_members_ts) >= HYBRID_MEMBERS_COOLDOWN_SEC
                if full_window or cooldown_elapsed:
                    try:
                        if eff_delay > 0:
                            await asyncio.sleep(eff_delay)
                        async for u in client.iter_participants(ent, limit=int(hybrid_member_limit)):
                            participants.append(u)
                        eff_cursors[members_ts_key] = time.time()
                        if participants:
                            actual_mode = "hybrid"
                    except AuthKeyDuplicatedError as exc:
                        raise FatalTelegramStop("stopped_on_auth_error", str(exc)) from exc
                    except FloodWaitError as fw:
                        if int(getattr(fw, "seconds", 0) or 0) > 60:
                            raise FatalTelegramStop(
                                "stopped_on_floodwait",
                                f"{ginfo['title']} iter_participants: FloodWait {fw.seconds}s",
                                flood_seconds=int(fw.seconds),
                            ) from fw
                        logger.warning(
                            "%s: participants FloodWait %ds -> falling back to posters",
                            ginfo["title"],
                            fw.seconds,
                        )
                    except (ChatAdminRequiredError, RPCError) as exc:
                        logger.info(
                            "%s: participants unavailable (%s), using posters",
                            ginfo["title"],
                            type(exc).__name__,
                        )

            try:
                messages, max_msg_id = await _read_group_messages(
                    client,
                    ent,
                    min_id=min_id,
                    msg_limit=int(msg_limit),
                    cutoff_dt=cutoff_dt,
                    delay_sec=eff_delay,
                )
            except FatalTelegramStop:
                raise
            except (FloodWaitError, RPCError) as exc:
                logger.warning("Message read failed for %s: %s", ginfo["title"], exc)
                group_reports.append(
                    {
                        **ginfo,
                        "cluster_id": cid,
                        "cluster_name": cluster["cluster_name"],
                        "tier_group": cluster["tier_group"],
                        "days_back": days_back,
                        "min_id_used": min_id,
                        "max_msg_id": min_id,
                        "mode_used": actual_mode,
                        "messages_in_window": 0,
                        "error": str(exc),
                        **compute_metrics_from_records([], 0),
                    }
                )
                continue

            sample_by_sender: dict[int, tuple[int, str]] = {}
            sender_ids: list[int] = []
            seen_sids: set[int] = set()
            user_hints: dict[int, Any] = {}

            if actual_mode == "hybrid":
                for u in participants:
                    uid = getattr(u, "id", None)
                    if uid is None or uid <= 0 or uid == me_id:
                        continue
                    user_hints[int(uid)] = u
                    if int(uid) not in seen_sids:
                        seen_sids.add(int(uid))
                        sender_ids.append(int(uid))

            for msg in messages:
                sid = getattr(msg, "sender_id", None)
                mid = int(getattr(msg, "id", 0) or 0)
                from_id = getattr(msg, "from_id", None)
                is_non_user = bool(getattr(msg, "post", False)) or (
                    from_id is not None
                    and from_id.__class__.__name__ in {"PeerChannel", "PeerChat"}
                )
                if sid is None or sid <= 0 or is_non_user or sid == me_id:
                    continue
                sid_i = int(sid)
                if sid_i not in user_hints and getattr(msg, "sender", None) is not None:
                    user_hints[sid_i] = getattr(msg, "sender", None)
                text = (getattr(msg, "message", None) or "").strip()
                if text and mid:
                    prev_id, _ = sample_by_sender.get(sid_i, (0, ""))
                    if mid >= prev_id:
                        sample_by_sender[sid_i] = (mid, text[:280])
                if sid_i not in seen_sids:
                    seen_sids.add(sid_i)
                    sender_ids.append(sid_i)

            group_records: list[dict[str, Any]] = []
            group_bots_skipped = 0
            profile_errors = 0

            for sid in sender_ids:
                profile = await fetch_profile_with_cache(
                    client,
                    sid,
                    user_hints.get(sid),
                    eff_cache,
                    delay_sec=eff_delay,
                )
                if profile is None:
                    profile_errors += 1
                    continue
                if profile.get("bot") or profile.get("deleted"):
                    group_bots_skipped += 1
                    dedup_bots_by_uid.add(int(sid))
                    cluster_bots_by_uid[cid].add(int(sid))
                    continue

                sample = sample_by_sender.get(sid, (0, ""))[1]
                rec = evaluate_profile(profile, sample, cluster=cluster, group_info=ginfo)
                rec["groups_seen"] = [
                    {
                        "cluster_id": cid,
                        "cluster_name": cluster["cluster_name"],
                        "group": ginfo["title"],
                        "sample": rec["sample"],
                        "icp_match": rec["icp_match"],
                    }
                ]
                group_records.append(rec)
                total_group_human_appearances += 1

                uid = int(profile["id"])
                if uid in cluster_records_by_uid[cid]:
                    cluster_records_by_uid[cid][uid] = choose_better_lead_record(
                        cluster_records_by_uid[cid][uid], rec
                    )
                else:
                    cluster_records_by_uid[cid][uid] = rec

                if uid in dedup_records_by_uid:
                    dedup_records_by_uid[uid] = choose_better_lead_record(
                        dedup_records_by_uid[uid], rec
                    )
                else:
                    dedup_records_by_uid[uid] = rec

            # Advance group cursor only after the whole group completes without fatal stop
            if max_msg_id > 0:
                eff_cursors[group_key] = max(min_id, int(max_msg_id))

            group_metrics = compute_metrics_from_records(group_records, group_bots_skipped)
            group_reports.append(
                {
                    **ginfo,
                    "cluster_id": cid,
                    "cluster_name": cluster["cluster_name"],
                    "tier_group": cluster["tier_group"],
                    "days_back": days_back,
                    "min_id_used": min_id,
                    "max_msg_id": int(max_msg_id),
                    "mode_used": actual_mode,
                    "participants_visible": len(participants) if actual_mode == "hybrid" else None,
                    "messages_in_window": len(messages),
                    "profile_lookup_errors": profile_errors,
                    **group_metrics,
                }
            )

    except AuthKeyDuplicatedError as exc:
        session_status = "stopped_on_auth_error"
        stop_reason = f"AuthKeyDuplicatedError: {exc}"
        logger.error(stop_reason)
    except FloodWaitError as fw:
        session_status = "stopped_on_floodwait"
        flood_wait_seconds = int(getattr(fw, "seconds", 0) or 0)
        stop_reason = f"FloodWaitError {flood_wait_seconds}s"
        logger.error(stop_reason)
    except FatalTelegramStop as exc:
        session_status = exc.status
        stop_reason = exc.reason
        flood_wait_seconds = exc.flood_seconds
        logger.error("Stopping immediately: %s (%s)", session_status, stop_reason)
    finally:
        if profile_cache_file:
            atomic_write_json(profile_cache_file, eff_cache)
        if cursors_file:
            atomic_write_json(cursors_file, eff_cursors)

        all_dedup_records = sorted(
            dedup_records_by_uid.values(),
            key=lambda r: (
                1 if r.get("icp_match") else 0,
                1 if r.get("intent_priority") == "high" else 0,
                1 if r.get("tier") == "tier1_whale" else 0,
                int(r.get("profile_quality_score") or 0),
            ),
            reverse=True,
        )
        if leads_out:
            atomic_write_jsonl(leads_out, all_dedup_records)

        global_totals = compute_metrics_from_records(all_dedup_records, len(dedup_bots_by_uid))
        cluster_summaries: list[dict[str, Any]] = []
        for cluster in active_clusters:
            cid = int(cluster["cluster_id"])
            c_groups = [g for g in group_reports if g["cluster_id"] == cid]
            c_metrics = compute_metrics_from_records(
                list(cluster_records_by_uid.get(cid, {}).values()),
                len(cluster_bots_by_uid.get(cid, set())),
            )
            c_metrics["unique_senders_sum_across_groups"] = sum(
                int(g.get("unique_senders") or 0) for g in c_groups
            )
            cluster_summaries.append(
                {
                    "cluster_id": cid,
                    "cluster_name": cluster["cluster_name"],
                    "tier_group": cluster["tier_group"],
                    "days_back": (
                        int(vip_days_back)
                        if str(cluster.get("tier_group") or "").upper() == "VIP"
                        else int(open_days_back)
                    ),
                    "groups_found": [g["title"] for g in c_groups],
                    **c_metrics,
                }
            )
        if include_extra_business and (cluster_records_by_uid.get(99) or any(g["cluster_id"] == 99 for g in group_reports)):
            c_groups_99 = [g for g in group_reports if g["cluster_id"] == 99]
            c_metrics_99 = compute_metrics_from_records(
                list(cluster_records_by_uid.get(99, {}).values()),
                len(cluster_bots_by_uid.get(99, set())),
            )
            cluster_summaries.append(
                {
                    "cluster_id": 99,
                    "cluster_name": "Cluster 99: Extra Business (Auto)",
                    "tier_group": "Open",
                    "days_back": int(open_days_back),
                    "groups_found": [g["title"] for g in c_groups_99],
                    **c_metrics_99,
                }
            )

        summary = {
            "generated_at_utc": ref_now.isoformat(),
            "session_file": session_label or None,
            "account_username": f"@{me_username}" if me_username else None,
            "account_id": me_id,
            "session_status": session_status,
            "stop_reason": stop_reason or None,
            "flood_wait_seconds": flood_wait_seconds,
            "msg_limit": int(msg_limit),
            "full_window": bool(full_window),
            "include_extra_business": bool(include_extra_business),
            "hybrid_member_limit": int(hybrid_member_limit),
            "groups_scanned": len(group_reports),
            "dedup_stats": {
                "total_group_human_appearances": total_group_human_appearances,
                "unique_humans_deduped": len(all_dedup_records),
                "cross_group_overlaps": total_group_human_appearances - len(all_dedup_records),
            },
            "totals": global_totals,
            "clusters": cluster_summaries,
            "groups": group_reports,
            "cursors_count": len(eff_cursors),
        }
        if summary_out:
            atomic_write_json(summary_out, summary)

    icp_records = [r for r in all_dedup_records if r.get("icp_match")]
    return {
        "summary": summary,
        "records": all_dedup_records,
        "icp_records": icp_records,
        "cursors": eff_cursors,
        "profile_cache": eff_cache,
    }


class _MetaHTMLParser(HTMLParser):
    """Lightweight stdlib HTML parser extracting `<title>`, meta description, and OpenGraph tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_title = False
        self._title_parts: list[str] = []
        self.meta_description = ""
        self.og_title = ""
        self.og_description = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t == "meta":
            attr_map = {str(k).lower(): str(v or "") for k, v in attrs if k}
            name_val = attr_map.get("name", "").strip().lower()
            prop_val = attr_map.get("property", "").strip().lower()
            content = attr_map.get("content", "").strip()
            if not content:
                return
            if name_val == "description" and not self.meta_description:
                self.meta_description = content
            elif (prop_val == "og:title" or name_val == "og:title") and not self.og_title:
                self.og_title = content
            elif (prop_val == "og:description" or name_val == "og:description") and not self.og_description:
                self.og_description = content

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and data:
            self._title_parts.append(data)


def _clean_html_text(raw: str, max_len: int) -> str:
    unescaped = html.unescape(str(raw or ""))
    collapsed = re.sub(r"\s+", " ", unescaped).strip()
    return collapsed[:max_len].strip()


def _extract_site_metadata(html_text: str) -> tuple[str, str]:
    if not html_text:
        return "", ""
    parser = _MetaHTMLParser()
    try:
        parser.feed(html_text[:200_000])
        parser.close()
    except (ValueError, AssertionError) as exc:
        logger.debug("HTML metadata parse warning: %s", exc)
    title = _clean_html_text("".join(parser._title_parts) or parser.og_title, 280)
    desc = _clean_html_text(parser.meta_description or parser.og_description, 480)
    return title, desc


class _MaxRedirectsHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 5


def _site_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi

        ctx.load_verify_locations(certifi.where())
    except (ImportError, OSError, ssl.SSLError) as exc:
        logger.debug("Using system default SSL store for site check: %s", exc)
    return ctx


def _default_site_fetch(
    url: str,
    *,
    timeout: float = 5.0,
    max_redirects: int = 5,
) -> tuple[int, str, str]:
    norm = _normalize_http_url(url)
    if not norm:
        return 0, str(url or ""), ""

    class _CappedRedirectHandler(_MaxRedirectsHandler):
        max_redirections = max(0, int(max_redirects))

    req = urllib.request.Request(
        norm,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(
        _CappedRedirectHandler(),
        urllib.request.HTTPSHandler(context=_site_ssl_context()),
    )
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            status = int(getattr(resp, "status", None) or resp.getcode() or 200)
            final_url = str(resp.geturl() or norm)
            raw_bytes = resp.read(200_000)
            return status, final_url, raw_bytes.decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        if 300 <= int(exc.code) < 400:
            logger.debug("Redirect loop or unresolved redirect (%s) for %s", exc.code, norm)
            return 0, str(exc.geturl() or norm), ""
        body = ""
        try:
            body = exc.read(80_000).decode("utf-8", "ignore")
        except (OSError, http.client.HTTPException) as read_exc:
            logger.debug("HTTPError body read failed for %s: %s", norm, read_exc)
        return int(exc.code), str(exc.geturl() or norm), body
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ) as exc:
        logger.debug("Site fetch failed for %s: %s", norm, exc)
        return 0, norm, ""


def _coerce_site_fetch_result(raw: Any, fallback_url: str) -> tuple[int, str, str]:
    if raw is None:
        return 0, fallback_url, ""
    if isinstance(raw, str):
        return 200, fallback_url, raw
    if isinstance(raw, (tuple, list)):
        if len(raw) >= 3:
            return int(raw[0] or 0), str(raw[1] or fallback_url), str(raw[2] or "")
        if len(raw) == 2:
            return int(raw[0] or 0), fallback_url, str(raw[1] or "")
        if len(raw) == 1:
            return int(raw[0] or 0), fallback_url, ""
    if isinstance(raw, Mapping):
        if raw.get("timeout") or raw.get("error"):
            return int(raw.get("status") or raw.get("status_code") or 0), str(
                raw.get("final_url") or raw.get("url") or fallback_url
            ), str(raw.get("html") or raw.get("text") or raw.get("body") or "")
        status = int(raw.get("status") if raw.get("status") is not None else (raw.get("status_code") or 200))
        final_url = str(raw.get("final_url") or raw.get("url") or fallback_url)
        html_body = str(raw.get("html") or raw.get("text") or raw.get("body") or "")
        if not html_body and (raw.get("title") or raw.get("description")):
            t = html.escape(str(raw.get("title") or ""))
            d = html.escape(str(raw.get("description") or ""))
            html_body = f"<html><head><title>{t}</title><meta name=\"description\" content=\"{d}\"></head></html>"
        return status, final_url, html_body
    if hasattr(raw, "status_code"):
        return (
            int(getattr(raw, "status_code") or 0),
            str(getattr(raw, "url", None) or fallback_url),
            str(getattr(raw, "text", None) or ""),
        )
    return 0, fallback_url, ""


def _is_parked_or_dead_response(
    status: int,
    final_url: str,
    html_text: str,
    title: str,
    description: str,
) -> bool:
    if status < 200 or status >= 400:
        return True
    probe = "\n".join((final_url, title, description, html_text[:6000]))
    if _PARKED_OR_DEAD_SITE_RE.search(probe):
        return True
    if _EXPIRED_WORD_RE.search(f"{final_url}\n{title}\n{description}"):
        return True
    visible = re.sub(r"\s+", " ", _VISIBLE_TAG_RE.sub(" ", html_text[:12000])).strip()
    if len(visible) < 1500 and _EXPIRED_WORD_RE.search(visible):
        return True
    return False


def _pick_lead_site_url(rec: Mapping[str, Any]) -> str:
    links = _extract_commercial_product_links(
        rec.get("website"),
        rec.get("project_url"),
        rec.get("site"),
        rec.get("url"),
        rec.get("product_links"),
        rec.get("bio"),
        rec.get("personal_channel"),
        rec.get("sample"),
        rec.get("links"),
    )
    return links[0] if links else ""


def _has_live_personal_channel(raw_pc: Any) -> bool:
    pc = str(raw_pc or "").strip()
    if not pc:
        return False
    return pc.lower() not in {"none", "null", "n/a", "-", "unknown"}


def verify_single_lead_site(
    rec: Mapping[str, Any],
    *,
    site_fetch_fn: Callable[..., Any] | None = None,
    timeout: float = 5.0,
    max_redirects: int = 5,
) -> tuple[dict[str, Any], str]:
    """Verify a single lead's website; return `(updated_record, outcome)`."""
    out = dict(rec)
    site_url = _pick_lead_site_url(out)
    if not site_url:
        out.setdefault("live_site_status", "")
        out.setdefault("live_site_title", "")
        out.setdefault("live_site_description", "")
        return out, "no_site"

    fetcher = site_fetch_fn or _default_site_fetch
    try:
        sig = inspect.signature(fetcher)
        kw: dict[str, Any] = {}
        if "timeout" in sig.parameters:
            kw["timeout"] = timeout
        if "max_redirects" in sig.parameters:
            kw["max_redirects"] = max_redirects
        raw_res = fetcher(site_url, **kw)
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        ValueError,
        RuntimeError,
    ) as exc:
        logger.debug("site_fetch_fn raised for %s: %s", site_url, exc)
        raw_res = (0, site_url, "")

    status, final_url, html_text = _coerce_site_fetch_result(raw_res, site_url)
    title, description = _extract_site_metadata(html_text)
    dead = _is_parked_or_dead_response(status, final_url, html_text, title, description)

    if not dead:
        out["live_site_url"] = final_url or site_url
        out["live_site_title"] = title
        out["live_site_description"] = description
        out["live_site_status"] = "alive"
        if not out.get("website"):
            out["website"] = final_url or site_url
        return out, "alive"

    is_high_intent = str(out.get("intent_priority") or "").strip().lower() == "high"
    has_pc = _has_live_personal_channel(out.get("personal_channel"))
    if is_high_intent or has_pc:
        out["live_site_status"] = "dead_rescued"
        out["live_site_url"] = ""
        out["live_site_title"] = ""
        out["live_site_description"] = ""
        return out, "dead_rescued"

    out["live_site_status"] = "dead_dropped"
    out["live_site_url"] = ""
    out["live_site_title"] = ""
    out["live_site_description"] = ""
    out["icp_match"] = False
    out["filter_verdict"] = "rejected_dead_site"
    out["non_icp_reason"] = "rejected_dead_site"
    out["hard_dropped"] = True
    out["hard_drop_reason"] = "hard_drop:rejected_dead_site"
    out["normalized_drop_reason"] = "rejected_dead_site"
    return out, "dead_dropped"


def verify_lead_sites(
    records: list[dict[str, Any]],
    *,
    max_workers: int = 8,
    site_fetch_fn: Callable[..., Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Verify lead websites concurrently using ThreadPoolExecutor(max_workers=8).

    Returns `(kept_records, all_annotated_records, stats)`.
    """
    if not records:
        return [], [], {
            "sites_checked": 0,
            "sites_alive": 0,
            "sites_dead_dropped": 0,
            "sites_dead_rescued": 0,
        }

    annotated: list[dict[str, Any]] = [dict(r) for r in records]
    outcomes: list[str] = ["no_site"] * len(records)

    with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
        future_map = {
            pool.submit(verify_single_lead_site, rec, site_fetch_fn=site_fetch_fn): idx
            for idx, rec in enumerate(records)
        }
        for fut in future_map:
            idx = future_map[fut]
            updated_rec, outcome = fut.result()
            annotated[idx] = updated_rec
            outcomes[idx] = outcome

    sites_alive = sum(1 for o in outcomes if o == "alive")
    sites_dead_dropped = sum(1 for o in outcomes if o == "dead_dropped")
    sites_dead_rescued = sum(1 for o in outcomes if o == "dead_rescued")
    sites_checked = sites_alive + sites_dead_dropped + sites_dead_rescued
    kept = [rec for rec, o in zip(annotated, outcomes) if o != "dead_dropped"]

    return kept, annotated, {
        "sites_checked": sites_checked,
        "sites_alive": sites_alive,
        "sites_dead_dropped": sites_dead_dropped,
        "sites_dead_rescued": sites_dead_rescued,
    }


def _host_has_ru_suffix(raw: str) -> bool:
    s = str(raw or "").strip()
    if not s or s.startswith("@") or any(ch.isspace() for ch in s):
        return False
    if "://" not in s:
        s = "https://" + s.lstrip("/")
    try:
        host = (urlparse(s).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    candidates = [host]
    try:
        candidates.append(host.encode("ascii").decode("idna").casefold())
    except UnicodeError as exc:
        logger.debug("IDNA decode failed for host %r: %s", host, exc)
    return any(cand.endswith(_RU_DOMAIN_SUFFIXES) for cand in candidates)


def detect_tim_lead_language(rec: Mapping[str, Any]) -> Literal["ru", "en"]:
    """Detect RU vs EN from name, bio, sample, group, live_site_* and .ru/.su/.рф/.by/.kz domains."""
    is_dead_site = str(rec.get("live_site_status") or "") in {"dead_rescued", "dead_dropped"}
    text_fields = (
        rec.get("name"),
        rec.get("first_name"),
        rec.get("last_name"),
        rec.get("bio"),
        rec.get("personal_channel"),
        rec.get("sample"),
        rec.get("group"),
        "" if is_dead_site else rec.get("live_site_title"),
        "" if is_dead_site else rec.get("live_site_description"),
    )
    for val in text_fields:
        if val and _CYRILLIC_RE.search(str(val)):
            return "ru"

    domain_candidates: list[str] = []
    for key in ("website", "live_site_url", "project_url", "site", "url"):
        val = str(rec.get(key) or "").strip()
        if val:
            domain_candidates.append(val)
    for key in ("product_links", "links"):
        vals = rec.get(key)
        if isinstance(vals, (list, tuple, set)):
            domain_candidates.extend(str(x) for x in vals if x)
        elif isinstance(vals, str) and vals.strip():
            domain_candidates.append(vals.strip())
    for raw_text in (rec.get("bio"), rec.get("personal_channel"), rec.get("sample")):
        if raw_text:
            domain_candidates.extend(extract_links(str(raw_text)))
            domain_candidates.extend(extract_product_links(str(raw_text)))

    for cand in domain_candidates:
        if _host_has_ru_suffix(cand):
            return "ru"
    return "en"


def _dead_site_domains(rec: Mapping[str, Any]) -> tuple[str, ...]:
    if str(rec.get("live_site_status") or "") != "dead_rescued":
        return ()
    hosts: list[str] = []
    for url in _extract_commercial_product_links(
        rec.get("website"),
        rec.get("project_url"),
        rec.get("site"),
        rec.get("url"),
        rec.get("live_site_url"),
        rec.get("product_links"),
        rec.get("bio"),
        rec.get("personal_channel"),
        rec.get("sample"),
        rec.get("links"),
    ):
        host = _url_hostname(url)
        if host and host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def _redact_domains_from_text(text: str, hosts: tuple[str, ...]) -> str:
    cleaned = str(text or "")
    for host in hosts:
        pat = re.compile(
            rf"(?:https?://)?(?:www\.)?{re.escape(host)}(?:/[^\s]*)?",
            re.IGNORECASE,
        )
        cleaned = pat.sub("", cleaned)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


_SAMPLE_SMALLTALK_RE = re.compile(
    r"(?:"
    r"запис[ьи]\s+эфира"
    r"|ссылк[ауи]\s+на\s+(?:созвон|зум|zoom|meet|звонок|эфир)"
    r"|кто\s+в\s+белграде"
    r"|кто\s+сейчас\s+в\b"
    r"|подскажите\s+(?:ресторан|кафе|бар|обменник|клинику|где\s+поесть)"
    r"|с\s+дн[её]м\s+рождени"
    r"|поиск\s+спикер[а-яё]*\s+в\s+менторск"
    r")",
    re.IGNORECASE,
)

_SAMPLE_BUSINESS_RE = re.compile(
    r"(?<!\w)(?:"
    r"marketing|growth|ugc|reels|tiktok|shorts|youtube|traffic|ads|cpa|cac|cpm|roas|seo|"
    r"funnel|conversion|launch(?:ing|ed)?|product|saas|app|ecom|e-com|e-commerce|store|brand|"
    r"agency|clients?|retainers?|content|video|creative|scale|scaling|leads?|users?|sales|"
    r"farm(?:ing|s)?|proxy|proxies|sims?|phones?|hiring|producer|creators?|smm|performance|"
    r"b2b|d2c|dtc|shopify|startup|revenue|mrr|arr|ltv|roi|"
    r"трафик[а-яё]*|реклам[а-яё]*|маркетинг[а-яё]*|продвижен[а-яё]*|ролик[а-яё]*|"
    r"видео[а-яё]*|креатив[а-яё]*|контент[а-яё]*|запуск[а-яё]*|запуст[а-яё]*|"
    r"продукт[а-яё]*|бренд[а-яё]*|агентств[а-яё]*|клиент[а-яё]*|"
    r"лид(?:а|у|ом|е|ы|ов|ам|ами|ах|огенерац[а-яё]*)?|"
    r"продаж[а-яё]*|вороно?к[а-яё]*|охват[а-яё]*|монетиз[а-яё]*|"
    r"рилс[а-яё]*|шортс[а-яё]*|ютуб[а-яё]*|тикток[а-яё]*|"
    r"креатор[а-яё]*|продюсер[а-яё]*|таргет[а-яё]*|директ[а-яё]*|"
    r"магазин[а-яё]*|приложен[а-яё]*|стартап[а-яё]*|сервис[а-яё]*"
    r")(?!\w)",
    re.IGNORECASE,
)

_NON_PERSON_GREETING_TOKENS = frozenset(
    {
        "admin",
        "administrator",
        "agency",
        "bot",
        "brand",
        "ceo",
        "cfo",
        "channel",
        "cmo",
        "cofounder",
        "company",
        "contact",
        "coo",
        "cto",
        "director",
        "founder",
        "group",
        "head",
        "help",
        "info",
        "labs",
        "manager",
        "marketing",
        "official",
        "owner",
        "product",
        "reklama",
        "sales",
        "shop",
        "smm",
        "store",
        "studio",
        "support",
        "team",
        "user",
        "агентство",
        "админ",
        "блог",
        "бренд",
        "группа",
        "канал",
        "команда",
        "магазин",
        "маркетинг",
        "менеджер",
        "основатель",
        "поддержка",
        "проект",
        "реклама",
        "сервис",
        "студия",
    }
)
_HONORIFIC_TOKENS = frozenset({"mr", "mrs", "ms", "dr", "prof"})

_EN_GREETING_RE = re.compile(r"^(?:hey|hi|hello)\b(?!-)", re.IGNORECASE)

_RU_GREETING_RE = re.compile(
    r"^(?:"
    r"(?:привет|приветствую|здравствуй(?:те)?|добрый[ \t]+(?:день|вечер)|доброе[ \t]+утро)\b"
    r"|[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9._-]{1,28},?[ \t]+"
    r"(?:привет|приветствую|здравствуй(?:те)?|добрый[ \t]+(?:день|вечер)|доброе[ \t]+утро)\b"
    r")",
    re.IGNORECASE,
)

_ALL_CAPS_GREETING_NAME_RE = re.compile(
    r"^(?:"
    r"[A-ZА-ЯЁ]{4,}(?:[,!][ \t]*|[ \t]+)(?i:привет|приветствую|здравствуй(?:те)?|добрый[ \t]+(?:день|вечер)|доброе[ \t]+утро|hey|hi|hello)\b"
    r"|(?i:hey|hi|hello|привет|приветствую|здравствуй(?:те)?|добрый[ \t]+(?:день|вечер)|доброе[ \t]+утро)[, \t]+[A-ZА-ЯЁ]{4,}\b"
    r")"
)


def _is_business_relevant_sample(sample: str) -> bool:
    """Return True only when a chat sample is commercial/business/marketing-relevant (never jokes/smalltalk)."""
    cleaned = re.sub(r"\s+", " ", str(sample or "")).strip()
    if len(cleaned) < 20:
        return False
    if _SAMPLE_SMALLTALK_RE.search(cleaned):
        return False
    return bool(_SAMPLE_BUSINESS_RE.search(cleaned))


def _strip_pipe_and_symbols(raw_name: str) -> str:
    s = str(raw_name or "").strip()
    if not s:
        return ""
    if "|" in s:
        parts = [p.strip() for p in s.split("|")]
        chosen = ""
        for part in parts:
            if re.sub(r"[\W\d_]+", "", part):
                chosen = part
                break
        s = chosen or parts[0]
    cleaned = re.sub(r"[^\w\s'-]|[\d_]", " ", s)
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_greeting_name(raw_name: str) -> str:
    """Extract a clean, naturally capitalized first name for greetings (or '' if unusable)."""
    raw = str(raw_name or "").strip()
    if not raw or raw.startswith("@"):
        return ""
    if "|" in raw:
        parts = [p.strip() for p in raw.split("|")]
        head = ""
        for part in parts:
            if re.sub(r"[\W\d_]+", "", part):
                head = part
                break
        if not head:
            return ""
    else:
        head = raw
    low_head = head.lower()
    if head.startswith("@") or low_head.startswith(("http://", "https://", "t.me/", "www.")):
        return ""

    cleaned = re.sub(r"[^\w\s'-]|[\d_]", " ", head)
    raw_tokens = [t.strip("-'") for t in cleaned.split() if t.strip("-'")]
    if not raw_tokens:
        return ""

    idx = 0
    while idx < len(raw_tokens) and raw_tokens[idx].lower() in _HONORIFIC_TOKENS:
        idx += 1
    if idx >= len(raw_tokens):
        return ""

    first = raw_tokens[idx]
    if first.lower() in {"http", "https", "www"}:
        return ""
    alpha_only = "".join(ch for ch in first if ch.isalpha())
    if len(alpha_only) < 3:
        return ""
    if first.casefold() in _NON_PERSON_GREETING_TOKENS:
        return ""
    if alpha_only.isupper() or alpha_only.islower():
        return first.title()
    return first


def _clean_display_name(raw_name: str) -> str:
    """Strip emojis/pipe metadata and de-shout ALL-CAPS words (>=3 letters) in display name."""
    raw = str(raw_name or "").strip()
    if not raw or raw.startswith("@"):
        return ""
    cleaned = _strip_pipe_and_symbols(raw)
    if not cleaned:
        return ""
    tokens: list[str] = []
    for tok in cleaned.split():
        alpha = "".join(ch for ch in tok if ch.isalpha())
        if len(alpha) >= 3 and alpha.isupper():
            tokens.append(tok.title())
        else:
            tokens.append(tok)
    joined = " ".join(tokens).strip()
    alpha_all = "".join(ch for ch in joined if ch.isalpha())
    if len(alpha_all) < 3:
        return ""
    return joined


def _has_natural_greeting(text: str, lang: Literal["ru", "en"]) -> bool:
    """Return True when the outreach message opens with a natural RU or EN Telegram greeting."""
    s = str(text or "").strip().lstrip("\"'«„")
    if not s:
        return False
    if lang == "ru":
        return bool(_RU_GREETING_RE.match(s))
    return bool(_EN_GREETING_RE.match(s))


def _has_all_caps_greeting_name(text: str) -> bool:
    """Return True when the first-line greeting addresses the recipient in ALL CAPS (>=4 chars)."""
    s = str(text or "").lstrip().lstrip("\"'«„")
    if not s:
        return False
    first_line = s.split("\n", 1)[0]
    return bool(_ALL_CAPS_GREETING_NAME_RE.match(first_line))


def validate_personalized_step1(
    text: str,
    lang: Literal["ru", "en"],
    *,
    forbidden_domains: tuple[str, ...] = (),
) -> tuple[bool, str]:
    """Strict validator for LLM-personalized Step 1 outreach messages."""
    s = str(text or "").strip()
    if not s:
        return False, "Empty message"
    if _LEGACY_BRAND_RE.search(s):
        return False, "Contains forbidden legacy brand name; use SoftUGC only"
    if _REVSHARE_CPA_RE.search(s):
        return False, "Contains forbidden revshare/CPA wording for Whales campaign"
    if "—" in s:
        return False, "Contains forbidden em-dash (—)"
    if "--" in s:
        return False, "Contains forbidden double hyphen (--)"
    if "{{" in s:
        return False, "Contains forbidden template brace ({{)"
    for host in forbidden_domains:
        if host and re.search(rf"(?<![a-z0-9-]){re.escape(host)}(?![a-z0-9-])", s, re.IGNORECASE):
            return False, f"Must not cite dead/unavailable website domain ({host})"
    ok_lang, lang_reason = check_copy_language(s, lang)
    if not ok_lang:
        return False, f"Language mismatch ({lang}): {lang_reason}"
    if _has_all_caps_greeting_name(s):
        return False, "ALL CAPS name in greeting; use normal capitalization"
    if not _has_natural_greeting(s, lang):
        return (
            False,
            "Missing opening greeting (start with 'Hey <Name>,'/'Hey,' for en or '<Name>, привет!'/'Привет!' for ru)",
        )
    if len(s) < 110:
        return False, f"Too short ({len(s)} chars; required 110..560)"
    if len(s) > 560:
        return False, f"Too long ({len(s)} chars; required 110..560)"
    if not re.search(r'[.?!][)"»\']*$', s):
        return False, "Truncated message (missing terminal punctuation .?!)"
    return True, ""


def _clean_llm_reply_text(raw_text: str) -> str:
    s = str(raw_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, Mapping):
                extracted = obj.get("step1_text") or obj.get("text") or obj.get("message")
                if isinstance(extracted, str) and extracted.strip():
                    s = extracted.strip()
        except ValueError as exc:
            logger.debug("LLM response looked like JSON but failed to parse: %s", exc)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {'"', "'"}:
        s = s[1:-1].strip()
    return s


def _build_personalized_fallback_step1(rec: Mapping[str, Any], lang: Literal["ru", "en"]) -> str:
    is_dead_rescued = str(rec.get("live_site_status") or "") == "dead_rescued"
    dead_hosts = _dead_site_domains(rec)
    bio = _redact_domains_from_text(str(rec.get("bio") or ""), dead_hosts)
    pc_text = _redact_domains_from_text(str(rec.get("personal_channel") or ""), dead_hosts)
    raw_sample = _redact_domains_from_text(str(rec.get("sample") or ""), dead_hosts)
    sample = raw_sample if _is_business_relevant_sample(raw_sample) else ""
    effective_bio = "\n".join(p for p in (bio, pc_text) if p).strip()

    website = "" if is_dead_rescued else _pick_lead_site_url(rec)
    site_title = "" if is_dead_rescued else str(rec.get("live_site_title") or "").strip()
    site_desc = "" if is_dead_rescued else str(rec.get("live_site_description") or "").strip()
    raw_name = _redact_domains_from_text(str(rec.get("name") or rec.get("username") or ""), dead_hosts)
    clean_first = _normalize_greeting_name(
        _redact_domains_from_text(str(rec.get("first_name") or raw_name), dead_hosts)
    ) or _normalize_greeting_name(raw_name)
    clean_name = _clean_display_name(raw_name)

    brand = ""
    if website:
        brand = _clean_domain_brand(website, effective_bio) or ""
    if not brand and site_title:
        brand = re.split(r"\s*[:|\-–—]\s*", site_title, maxsplit=1)[0].strip()[:40]
    if not brand:
        brand = clean_product_name(raw_name, website, effective_bio)
    if is_invalid_product_name(brand):
        brand = ""

    buyer_type = str(rec.get("buyer_type") or "").strip().lower()
    if buyer_type == "agency":
        copy_profile = "agency_whitelabel_ru" if lang == "ru" else "agency_whitelabel_en"
    else:
        copy_profile = "whale_mass_ru" if lang == "ru" else "whale_mass"

    group_raw = str(rec.get("group") or rec.get("group_username") or "").strip()
    if lang == "en" and _CYRILLIC_RE.search(group_raw):
        group_raw = str(rec.get("group_username") or rec.get("cluster_name") or "").strip()
    if lang == "en" and _CYRILLIC_RE.search(group_raw):
        group_raw = ""

    their_angle_parts = [p for p in (site_title, site_desc, effective_bio, sample) if p]
    their_angle = ". ".join(their_angle_parts)[:500]
    category = _map_buyer_type_to_category(buyer_type)

    seq = build_outreach_sequence(
        {
            "name": clean_first or clean_name,
            "first_name": clean_first,
            "company": brand or clean_name,
            "website": website,
            "category": category,
            "their_angle": their_angle,
            "group": group_raw,
            "source": "tg_groups",
            "lead_source": "tg_groups",
            "segment": "whale",
            "language": lang,
        },
        copy_profile=copy_profile,
        segment="whale",
        language=lang,
        provider="telegram",
        use_llm=False,
    )
    candidate = sanitize_copy_text(seq.step1_text)
    if len(candidate) > 560:
        paragraphs = [p.strip() for p in candidate.split("\n\n") if p.strip()]
        if len(paragraphs) > 2:
            compact = f"{paragraphs[0]}\n\n{paragraphs[-1]}"
            if len(compact) <= 560:
                candidate = compact
        if len(candidate) > 560:
            candidate = candidate[:557].rstrip() + "?"
    ok, _ = validate_personalized_step1(candidate, lang, forbidden_domains=dead_hosts)
    if ok:
        return candidate

    if lang == "ru":
        grp_note = f" из чата «{group_raw}»" if group_raw else ""
        subj = brand or "вашего проекта"
        safe_text = sanitize_copy_text(
            f"Привет! Увидел твой профиль{grp_note}. "
            f"Мы в SoftUGC делаем поток реалистичных AI UGC роликов на своей сетке аккаунтов: "
            f"183.5M органических просмотров за 90 дней на US/EU consumer apps и ecom без съёмок. "
            f"Показать 3 коротких примера, как это может работать для {subj}?"
        )
    else:
        grp_note = f" from {group_raw}" if group_raw else ""
        subj = brand or "your product"
        safe_text = sanitize_copy_text(
            f"Hey! Saw your profile{grp_note} and what you're building. "
            f"We run SoftUGC, producing AI short-form UGC on our owned account network "
            f"(183.5M organic views over 90 days across US/EU consumer apps & ecom, zero shoots). "
            f"Want to see 3 quick demo reels tailored for {subj}?"
        )
    safe_text = safe_text.strip()
    if len(safe_text) > 560:
        safe_text = safe_text[:557].rstrip() + "?"
    return safe_text


def _build_personalization_messages(
    rec: Mapping[str, Any],
    lang: Literal["ru", "en"],
) -> list[dict[str, str]]:
    is_dead_rescued = str(rec.get("live_site_status") or "") == "dead_rescued"
    dead_hosts = _dead_site_domains(rec)
    buyer_type = str(rec.get("buyer_type") or "").strip().lower()
    is_agency = buyer_type == "agency"

    group_raw = str(rec.get("group") or rec.get("group_username") or "Telegram").strip()
    if lang == "en" and _CYRILLIC_RE.search(group_raw):
        group_raw = str(rec.get("group_username") or rec.get("cluster_name") or "Telegram group").strip()
    if lang == "en" and _CYRILLIC_RE.search(group_raw):
        group_raw = "Telegram founder group"

    bio = _redact_domains_from_text(str(rec.get("bio") or ""), dead_hosts)
    pc_text = _redact_domains_from_text(str(rec.get("personal_channel") or ""), dead_hosts)
    sample = _redact_domains_from_text(str(rec.get("sample") or ""), dead_hosts)
    live_title = "" if is_dead_rescued else str(rec.get("live_site_title") or "").strip()
    live_desc = "" if is_dead_rescued else str(rec.get("live_site_description") or "").strip()
    website = "" if is_dead_rescued else _pick_lead_site_url(rec)

    if is_agency:
        offer_angle = (
            "SoftUGC white-label AI UGC engine + owned account network for agencies (183.5M organic short-form views over 90 days across US/EU consumer apps & ecom, zero shoots, wholesale retainer for client campaigns)"
            if lang == "en"
            else "SoftUGC как white-label движок AI UGC роликов + своя сетка аккаунтов для агентств под клиентские проекты (183.5M органических просмотров за 90 дней в US/EU consumer apps и ecom, без съёмок)"
        )
    else:
        offer_angle = (
            "SoftUGC organic short-form AI UGC engine on an owned account network (183.5M organic short-form views over 90 days across US/EU consumer apps & ecom, zero shoots, far cheaper than manual clippers)"
            if lang == "en"
            else "SoftUGC даёт поток органических AI UGC роликов на собственной сетке аккаунтов (183.5M просмотров за 90 дней на US/EU consumer apps и ecom, без съёмок, в разы дешевле ручных клипперов)"
        )

    if lang == "ru":
        system_prompt = (
            "Ты пишешь живое первое личное сообщение в Telegram от основателя SoftUGC на естественном русском языке.\n"
            "Правила:\n"
            "1. ВСЕГДА начинай сообщение с короткого естественного приветствия для Telegram "
            "(«<Имя>, привет!» или «Привет!» если `first_name` пустой), никогда не начинай сразу с питча без приветствия "
            "и НИКОГДА не пиши имя получателя КАПСОМ (используй нормальный регистр из `first_name`, например Katrin вместо KATRIN). "
            "Всего строго 3-4 коротких естественных предложения, длина строго 110-560 символов.\n"
            "2. Органично упомяни общий Telegram-чат (`group`) и конкретную бизнес-деталь из `bio`, `personal_channel` или живого сайта "
            "(`live_site_title`/`live_site_description`, если переданы); поле `sample` используй ТОЛЬКО когда оно передано в JSON и относится к бизнесу. "
            "НИКОГДА не цитируй шутки, поговорки, личные реплики или болтовню из чата.\n"
            f"3. Ценность: {offer_angle}.\n"
            "4. Закрой мягким вопросом (CTA), без давления.\n"
            "5. ЗАПРЕЩЕНО: шаблонные вступления («Меня зовут...», «Надеюсь, у вас всё хорошо», «Пишу вам с предложением», «Доброго времени суток»), "
            "длинные тире (—), двойные дефисы (--), фигурные скобки ({{), revshare/CPA, устаревшие названия бренда (строго SoftUGC).\n"
            "6. Never expand, transliterate, or guess a different/gendered name from a short or Latin first name (e.g. keep 'Madi' as 'Madi' or omit the name, never turn 'Madi' into 'Мадина'). Верни ТОЛЬКО текст сообщения."
        )
    else:
        system_prompt = (
            "You write a natural, human first Telegram DM from SoftUGC in concise founder-to-founder English.\n"
            "Rules:\n"
            "1. ALWAYS open with a short natural Telegram greeting (`Hey <Name>,` using `first_name`, or `Hey,` if `first_name` is empty), "
            "never jump straight into a pitch without a greeting, and NEVER write the recipient's name in ALL CAPS (use normal capitalization like `Katrin`). "
            "Strictly 3-4 short, natural human sentences total, length strictly 110-560 characters.\n"
            "2. Naturally reference the shared Telegram group (`group`) plus concrete business context from `bio`, `personal_channel`, or live site title/description (if provided); "
            "use `sample` ONLY when present in the JSON and business-relevant. NEVER quote jokes, casual remarks, personal sayings, or smalltalk.\n"
            f"3. Value prop: {offer_angle}.\n"
            "4. End with a soft question CTA.\n"
            "5. STRICTLY FORBIDDEN: cliche openers ('Hope this finds you well', 'I hope you are doing well', 'Just wanted to reach out', 'Touching base', 'Quick question'), "
            "em-dashes (—), double hyphens (--), double curly braces ({{), revshare/CPA, or any legacy brand name (ONLY SoftUGC).\n"
            "6. Never expand, transliterate, or guess a different/gendered name from a short or Latin first name (e.g. keep 'Madi' as 'Madi' or omit the name, never turn 'Madi' into 'Мадина'). Return ONLY the message text."
        )

    raw_name_field = _redact_domains_from_text(str(rec.get("name") or ""), dead_hosts)
    raw_first_field = _redact_domains_from_text(str(rec.get("first_name") or ""), dead_hosts)
    normalized_first_name = (
        _normalize_greeting_name(raw_first_field or raw_name_field)
        or _normalize_greeting_name(raw_name_field)
    )
    clean_name = _clean_display_name(raw_name_field or raw_first_field)
    sample_relevant = _is_business_relevant_sample(sample)

    context_obj: dict[str, Any] = {
        "language": lang,
        "name": clean_name,
        "first_name": normalized_first_name,
        "group": group_raw,
        "buyer_type": buyer_type or "buyer",
        "tier": str(rec.get("tier") or "tier2_mass"),
        "intent_priority": str(rec.get("intent_priority") or "normal"),
        "bio": bio[:350],
        "personal_channel": pc_text[:350],
    }
    if sample_relevant:
        context_obj["sample"] = sample[:350]
    if not is_dead_rescued:
        if website:
            context_obj["website"] = website
        if live_title:
            context_obj["live_site_title"] = live_title
        if live_desc:
            context_obj["live_site_description"] = live_desc
    else:
        context_obj["site_note"] = (
            "Website is dead/unavailable; DO NOT mention any website URL or domain. "
            "Anchor on their personal_channel, bio, shared group, and business context (if sample is provided)."
        )

    user_prompt = (
        "Write one personalized first Telegram DM for this lead using the context JSON below:\n"
        + json.dumps(context_obj, ensure_ascii=False, indent=2)
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _invoke_llm_fn(llm_fn: Callable[..., Any], messages: list[dict[str, str]]) -> str:
    sig = inspect.signature(llm_fn)
    kw: dict[str, Any] = {}
    if "max_tokens" in sig.parameters:
        kw["max_tokens"] = 2400
    if "temperature" in sig.parameters:
        kw["temperature"] = 0.5
    if "timeout" in sig.parameters:
        kw["timeout"] = 45
    res = llm_fn(messages, **kw)
    if isinstance(res, (tuple, list)):
        raw = str(res[0] or "") if res else ""
    elif isinstance(res, Mapping):
        raw = str(res.get("content") or res.get("text") or res.get("step1_text") or "")
    else:
        raw = str(res or "")
    return _clean_llm_reply_text(raw)


def personalize_single_lead(
    rec: Mapping[str, Any],
    *,
    llm_fn: Callable[..., Any] | None = None,
    max_attempts: int = 2,
) -> dict[str, Any]:
    """Generate and strictly validate personalized Step 1 for a single lead with retry + fallback."""
    out = dict(rec)
    lang = detect_tim_lead_language(out)
    dead_hosts = _dead_site_domains(out)
    messages = _build_personalization_messages(out, lang)
    active_llm = llm_fn or chat_with_model

    chosen_text = ""
    personalization_source = "fallback"
    attempts = max(1, int(max_attempts))

    for attempt_idx in range(attempts):
        try:
            candidate = _invoke_llm_fn(active_llm, list(messages))
        except (
            RuntimeError,
            OSError,
            ValueError,
            TypeError,
            urllib.error.URLError,
            http.client.HTTPException,
        ) as exc:
            logger.debug(
                "LLM personalization attempt %d failed for @%s: %s",
                attempt_idx + 1,
                out.get("username"),
                exc,
            )
            candidate = ""

        ok, reason = validate_personalized_step1(
            candidate,
            lang,
            forbidden_domains=dead_hosts,
        )
        if ok:
            chosen_text = candidate
            personalization_source = "llm"
            break

        if attempt_idx + 1 < attempts:
            greeting_hint = (
                "start with a natural greeting ('<Имя>, привет!' or 'Привет!') with normal-cased name (NEVER ALL CAPS)"
                if lang == "ru"
                else "start with a natural greeting ('Hey <Name>,' or 'Hey,') with normal-cased name (NEVER ALL CAPS)"
            )
            messages.append({"role": "assistant", "content": candidate})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Rejected ({reason}). Rewrite fixing this exact issue. "
                        f"Requirements: {greeting_hint}, 3-4 short natural sentences ending cleanly with terminal punctuation (.?!), "
                        f"strict {lang} language, 110-560 chars, SoftUGC only, ZERO — or -- or {{."
                    ),
                }
            )

    if not chosen_text:
        chosen_text = _build_personalized_fallback_step1(out, lang)
        personalization_source = "fallback"

    out["step1_text"] = chosen_text
    out["language"] = lang
    out["live_site_title"] = str(out.get("live_site_title") or "")
    out["live_site_description"] = str(out.get("live_site_description") or "")
    out["personalization_source"] = personalization_source
    return out


def personalize_leads_llm(
    records: list[dict[str, Any]],
    *,
    max_workers: int = 6,
    llm_fn: Callable[..., Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Personalize Step 1 messages concurrently with ThreadPoolExecutor(max_workers=6)."""
    if not records:
        return [], {"personalized_llm_count": 0, "personalized_fallback_count": 0}

    results: list[dict[str, Any]] = [dict(r) for r in records]
    with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
        future_map = {
            pool.submit(personalize_single_lead, rec, llm_fn=llm_fn): idx
            for idx, rec in enumerate(records)
        }
        for fut in future_map:
            idx = future_map[fut]
            results[idx] = fut.result()

    llm_count = sum(1 for r in results if r.get("personalization_source") == "llm")
    fallback_count = sum(1 for r in results if r.get("personalization_source") == "fallback")
    return results, {
        "personalized_llm_count": llm_count,
        "personalized_fallback_count": fallback_count,
    }


def load_jsonl_records(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"JSONL input file not found: {p}")
    rows: list[dict[str, Any]] = []
    for lineno, raw_line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            logger.warning("Skipping malformed JSONL line %d in %s: %s", lineno, p, exc)
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def filter_loaded_jsonl_records(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Filter pre-collected JSONL records to qualified ICP leads + re-apply strict anti-noise."""
    dedup_by_key: dict[str, dict[str, Any]] = {}
    pre_filter_icp = 0
    dropped_invalid_or_non_icp = 0
    anti_noise_dropped = 0
    drop_breakdown: dict[str, int] = {}

    for raw_rec in records:
        if not raw_rec.get("icp_match"):
            dropped_invalid_or_non_icp += 1
            continue
        if raw_rec.get("bot") or raw_rec.get("deleted"):
            dropped_invalid_or_non_icp += 1
            continue
        username = str(raw_rec.get("username") or "").strip().lstrip("@")
        if not is_valid_tg_username(username):
            dropped_invalid_or_non_icp += 1
            continue
        pre_filter_icp += 1

        rec = dict(raw_rec)
        rec["username"] = username
        bio = str(rec.get("bio") or "").strip()
        pc_text = str(rec.get("personal_channel") or "").strip()
        sample = str(rec.get("sample") or "").strip()
        effective_bio = "\n".join(p for p in (bio, pc_text) if p).strip()
        first_name = str(rec.get("first_name") or "").strip()
        last_name = str(rec.get("last_name") or "").strip()
        name = str(rec.get("name") or " ".join(p for p in (first_name, last_name) if p)).strip()

        rec["group"] = str(rec.get("group") or "")
        rec["sample"] = sample
        rec["bio"] = bio
        rec["personal_channel"] = pc_text
        rec["buyer_type"] = str(rec.get("buyer_type") or "").strip() or detect_buyer_type(
            effective_bio, sample
        )
        rec["intent_priority"] = str(rec.get("intent_priority") or "").strip() or (
            "high" if has_buyer_intent(sample) else "normal"
        )
        rec["tier"] = str(rec.get("tier") or "").strip() or classify_tier(
            bio,
            str(rec.get("role") or "") or categorize(effective_bio),
            sample,
            buyer_type=rec["buyer_type"],
            intent_priority=rec["intent_priority"],
            personal_channel_text=pc_text,
        )
        rec["product_links"] = _extract_commercial_product_links(
            rec.get("product_links"),
            rec.get("website"),
            rec.get("project_url"),
            rec.get("site"),
            rec.get("url"),
            bio,
            pc_text,
            sample,
            rec.get("links"),
        )
        existing_verdict = str(rec.get("filter_verdict") or "").strip()
        if existing_verdict.lower().startswith(("rejected", "hard_drop", "dropped")):
            anti_noise_dropped += 1
            drop_breakdown[existing_verdict] = drop_breakdown.get(existing_verdict, 0) + 1
            continue

        drop_key = ""
        if is_spam_shill(
            {"name": name, "username": username, "bio": effective_bio, "sample": sample}
        ):
            drop_key = "spam_shill"
        else:
            hard_dropped, hard_reason = is_hard_dropped_profile(bio, sample, pc_text)
            if hard_dropped:
                drop_key = normalize_hard_drop_key(hard_reason)
            else:
                drop_key = strict_anti_noise_reason(rec, sample=sample)

        if drop_key:
            anti_noise_dropped += 1
            drop_breakdown[drop_key] = drop_breakdown.get(drop_key, 0) + 1
            continue

        rec["filter_verdict"] = existing_verdict or "passed"
        dedup_key = (
            f"id:{int(rec['id'])}"
            if rec.get("id") not in (None, "", 0)
            else f"u:{username.lower()}"
        )
        if dedup_key in dedup_by_key:
            dedup_by_key[dedup_key] = choose_better_lead_record(dedup_by_key[dedup_key], rec)
        else:
            dedup_by_key[dedup_key] = rec

    kept = sorted(
        dedup_by_key.values(),
        key=lambda r: (
            1 if r.get("intent_priority") == "high" else 0,
            1 if r.get("tier") == "tier1_whale" else 0,
            int(r.get("profile_quality_score") or 0),
        ),
        reverse=True,
    )
    return kept, {
        "loaded_total": len(records),
        "pre_filter_icp": pre_filter_icp,
        "dropped_invalid_or_non_icp": dropped_invalid_or_non_icp,
        "anti_noise_dropped": anti_noise_dropped,
        "anti_noise_drop_breakdown": drop_breakdown,
        "qualified_after_filter": len(kept),
    }


def run_from_jsonl_pipeline(
    jsonl_path: str | Path,
    *,
    leads_out: str | Path | None = None,
    summary_out: str | Path | None = None,
    verify_sites: bool = False,
    personalize_llm: bool = False,
    site_fetch_fn: Callable[..., Any] | None = None,
    llm_fn: Callable[..., Any] | None = None,
    site_workers: int = 8,
    llm_workers: int = 6,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Offline JSONL re-qualification, site verification, and LLM personalization pipeline."""
    ref_now = now_utc or datetime.now(timezone.utc)
    raw_records = load_jsonl_records(jsonl_path)
    kept_records, filter_stats = filter_loaded_jsonl_records(raw_records)

    site_stats = {
        "sites_checked": 0,
        "sites_alive": 0,
        "sites_dead_dropped": 0,
        "sites_dead_rescued": 0,
    }
    if verify_sites and kept_records:
        kept_records, _annotated, site_stats = verify_lead_sites(
            kept_records,
            max_workers=site_workers,
            site_fetch_fn=site_fetch_fn,
        )

    pers_stats = {
        "personalized_llm_count": 0,
        "personalized_fallback_count": 0,
    }
    if personalize_llm and kept_records:
        kept_records, pers_stats = personalize_leads_llm(
            kept_records,
            max_workers=llm_workers,
            llm_fn=llm_fn,
        )

    if leads_out:
        atomic_write_jsonl(leads_out, kept_records)

    summary = {
        "generated_at_utc": ref_now.isoformat(),
        "mode": "from_jsonl",
        "source_jsonl": str(jsonl_path),
        "session_status": "ok",
        **filter_stats,
        **site_stats,
        **pers_stats,
        "final_icp_matched": len(kept_records),
        "totals": compute_metrics_from_records(kept_records, 0),
    }
    if summary_out:
        atomic_write_json(summary_out, summary)

    return {
        "summary": summary,
        "records": kept_records,
        "icp_records": kept_records,
    }


def _map_buyer_type_to_category(buyer_type: str) -> str:
    bt = (buyer_type or "").strip().lower()
    if bt == "ai_app":
        return "SaaS / AI app"
    if bt == "saas_b2b":
        return "SaaS / B2B"
    if bt == "ecom":
        return "E-com / D2C"
    if bt == "web3":
        return "Web3 / Crypto"
    if bt == "agency":
        return "Growth / Performance"
    return "SaaS / B2B"


def build_mcp_lead_from_tim_record(rec: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Convert a qualified `tim.session` record (`icp_match=True` + `@username`) into a Whales EN/RU MCP payload."""
    if not rec.get("icp_match"):
        return None
    if str(rec.get("live_site_status") or "") == "dead_dropped":
        return None
    username = str(rec.get("username") or "").strip().lstrip("@")
    if not is_valid_tg_username(username) or username.lower().endswith("bot"):
        return None

    is_dead_rescued = str(rec.get("live_site_status") or "") == "dead_rescued"
    dead_hosts = _dead_site_domains(rec)
    bio = str(rec.get("bio") or "").strip()
    pc_text = str(rec.get("personal_channel") or "").strip()
    if is_dead_rescued:
        bio = _redact_domains_from_text(bio, dead_hosts)
        pc_text = _redact_domains_from_text(pc_text, dead_hosts)
    effective_bio = "\n".join(p for p in (bio, pc_text) if p)
    sample = str(rec.get("sample") or "").strip()
    if is_dead_rescued:
        sample = _redact_domains_from_text(sample, dead_hosts)
    name = str(rec.get("name") or username).strip()

    if is_dead_rescued:
        website = ""
    else:
        website = str(rec.get("live_site_url") or "").strip() or _pick_lead_site_url(rec)
        if website:
            website = pick_best_product_url({"website": website}) or website

    explicit_lang = str(rec.get("language") or "").strip().lower()
    if explicit_lang in {"ru", "en"}:
        eff_lang: Literal["ru", "en"] = explicit_lang  # type: ignore[assignment]
    else:
        eff_lang = detect_tim_lead_language(rec)
    is_ru = eff_lang == "ru"
    target_campaign = CAMPAIGN_WHALES_RU_TG if is_ru else CAMPAIGN_WHALES_EN_TG
    buyer_type = str(rec.get("buyer_type") or "").strip().lower()
    if buyer_type == "agency":
        copy_profile = "agency_whitelabel_ru" if is_ru else "agency_whitelabel_en"
    else:
        copy_profile = "whale_mass_ru" if is_ru else "whale_mass"

    live_site_title = "" if is_dead_rescued else str(rec.get("live_site_title") or "").strip()
    live_site_desc = "" if is_dead_rescued else str(rec.get("live_site_description") or "").strip()

    brand = _clean_domain_brand(website, effective_bio) if website else ""
    if not brand and live_site_title:
        brand = re.split(r"\s*[:|\-–—]\s*", live_site_title, maxsplit=1)[0].strip()[:40]
    if not brand:
        brand = clean_product_name(name, website, effective_bio)
    company = None if is_invalid_product_name(brand) else brand

    category = _map_buyer_type_to_category(buyer_type)
    angle_parts = [p for p in (live_site_title, live_site_desc, effective_bio, sample) if p]
    their_angle = ". ".join(angle_parts)[:500].strip()
    if not their_angle:
        grp_lbl = str(rec.get("group_username") or rec.get("group") or "Telegram")
        their_angle = (
            f"Активный участник {grp_lbl}" if is_ru else f"Active founder/operator in {grp_lbl}"
        )

    grp_ref = (
        f"@{str(rec.get('group_username')).lstrip('@')}"
        if rec.get("group_username")
        else str(rec.get("group") or "")
    )
    if not is_ru and re.search(r"[\u0400-\u04FF]", grp_ref):
        grp_ref = str(rec.get("cluster_name") or "Telegram VIP/Open group")
    note = f"Группа: {grp_ref}" if is_ru else f"TG Group: {grp_ref}"

    raw_role = str(rec.get("role") or "").strip()
    clean_role = raw_role if raw_role in {"Founder", "Marketing"} else None

    seq = build_outreach_sequence(
        {
            "name": name,
            "company": company or name,
            "website": website,
            "category": category,
            "their_angle": their_angle,
            "note": note,
            "group": grp_ref,
            "source": "tg_groups",
            "lead_source": "tg_groups",
            "segment": "whale",
            "language": eff_lang,
        },
        copy_profile=copy_profile,
        segment="whale",
        language=eff_lang,
        provider="telegram",
        use_llm=False,
    )

    custom_s1 = str(rec.get("step1_text") or "").strip()
    if custom_s1:
        ok_custom, _ = validate_personalized_step1(
            custom_s1,
            eff_lang,
            forbidden_domains=dead_hosts,
        )
        eff_step1 = sanitize_copy_text(custom_s1) if ok_custom else seq.step1_text
    else:
        eff_step1 = seq.step1_text

    raw_uid = rec.get("id")
    tg_uid: int | None = None
    if raw_uid not in (None, "", 0):
        try:
            tg_uid = int(raw_uid)
        except (TypeError, ValueError):
            tg_uid = None

    payload: dict[str, Any] = {
        "username": username,
        "telegram_user_id": tg_uid,
        "name": name,
        "company": company,
        "website": website or None,
        "category": category,
        "their_angle": their_angle,
        "our_angle": eff_step1,
        "hook": seq.step2_text,
        "first_touch": eff_step1,
        "step1_text": eff_step1,
        "step2_text": seq.step2_text,
        "step3_text": seq.step3_text,
        "audience": str(rec.get("audience") or seq.audience),
        "lead_source": "tg_groups",
        "source": "tg_groups",
        "segment": "whale",
        "language": eff_lang,
        "provider": "telegram",
        "note": note,
        "icp_score": 88 if rec.get("tier") == "tier1_whale" else 76,
    }
    if clean_role and clean_role not in NON_BUYER_ROLES:
        payload["role"] = clean_role
        payload["roles"] = [clean_role]
    return target_campaign, payload


def _push_batch_via_ssh(
    ssh_host: str,
    campaign_name: str,
    leads: list[dict[str, Any]],
    *,
    ssh_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    remote_py = (
        "import json, sys; "
        "from app.db import connect; "
        "from app.mcp_server import call_mcp_tool_handler; "
        "payload = json.loads(sys.stdin.read()); "
        "conn = connect('/opt/crmtg/data/crm.db'); "
        "res = call_mcp_tool_handler(conn, 'ingest_discovered_leads', payload); "
        "conn.close(); "
        "print(json.dumps(res, ensure_ascii=False))"
    )
    b64_py = base64.b64encode(remote_py.encode("utf-8")).decode("ascii")
    remote_cmd = (
        f"cd /opt/crmtg && /opt/crmtg/.venv/bin/python -c "
        f"\"import base64; exec(base64.b64decode('{b64_py}').decode())\""
    )
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=15",
        ssh_host,
        remote_cmd,
    ]
    stdin_payload = json.dumps(
        {
            "campaign_name": campaign_name,
            "enroll_in_campaign": True,
            "leads": leads,
        },
        ensure_ascii=False,
    )
    runner = ssh_runner or subprocess.run
    proc = runner(
        cmd,
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    rc = int(getattr(proc, "returncode", 0) or 0)
    stdout = str(getattr(proc, "stdout", "") or "").strip()
    stderr = str(getattr(proc, "stderr", "") or "").strip()
    if rc != 0:
        raise RuntimeError(f"SSH ingest failed (rc={rc}): {stderr or stdout}")
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return {"ok": True, "processed": len(leads)}
    return json.loads(lines[-1])


def push_tim_leads_to_prod(
    records: list[dict[str, Any]],
    *,
    pushed_file: str | Path | None = None,
    ssh_host: str = DEFAULT_SSH_HOST,
    mcp_url: str | None = None,
    api_key: str | None = None,
    conn: Any = None,
    db_path: str | Path | None = None,
    ssh_runner: Callable[..., Any] | None = None,
    batch_size: int = 50,
) -> dict[str, Any]:
    """Push ONLY new `icp_match=True` leads with `@username` to Whales EN/RU TG (0 sends)."""
    pushed_state = load_json_dict(pushed_file) if pushed_file else {}
    pushed_ids_raw = pushed_state.get("pushed_ids")
    pushed_ids: set[str] = {str(x) for x in pushed_ids_raw} if isinstance(pushed_ids_raw, list) else set()

    by_campaign: dict[str, list[dict[str, Any]]] = {
        CAMPAIGN_WHALES_EN_TG: [],
        CAMPAIGN_WHALES_RU_TG: [],
    }
    seen_uids: set[str] = set()
    skipped_already_pushed = 0
    skipped_ineligible = 0

    for rec in records:
        uid_str = str(rec.get("id") or "")
        if uid_str and uid_str in pushed_ids:
            skipped_already_pushed += 1
            continue
        if uid_str and uid_str in seen_uids:
            continue
        built = build_mcp_lead_from_tim_record(rec)
        if built is None:
            skipped_ineligible += 1
            continue
        camp_name, payload = built
        if uid_str:
            seen_uids.add(uid_str)
        by_campaign.setdefault(camp_name, []).append(payload)

    report: dict[str, Any] = {
        "ok": True,
        "skipped_already_pushed": skipped_already_pushed,
        "skipped_ineligible": skipped_ineligible,
        "campaigns": {},
        "total_sent_to_ingest": 0,
        "created_leads": 0,
        "enrolled_in_campaign": 0,
        "skipped_duplicates": 0,
        "skipped_non_icp": 0,
    }

    use_mcp_direct = bool(conn is not None or db_path is not None or (mcp_url and mcp_url.strip()))
    step = max(1, int(batch_size))

    for camp_name, items in by_campaign.items():
        if not items:
            continue
        camp_agg = {
            "submitted": len(items),
            "created_leads": 0,
            "updated_leads": 0,
            "enrolled_in_campaign": 0,
            "skipped_duplicates": 0,
            "skipped_non_icp": 0,
        }
        for start in range(0, len(items), step):
            chunk = items[start : start + step]
            if use_mcp_direct:
                res = push_leads_via_mcp(
                    chunk,
                    enroll_in_campaign=True,
                    campaign_name=camp_name,
                    mcp_url=mcp_url,
                    api_key=api_key,
                    conn=conn,
                    db_path=db_path,
                )
            else:
                res = _push_batch_via_ssh(
                    ssh_host,
                    camp_name,
                    chunk,
                    ssh_runner=ssh_runner,
                )
            for k in (
                "created_leads",
                "updated_leads",
                "enrolled_in_campaign",
                "skipped_duplicates",
                "skipped_non_icp",
            ):
                camp_agg[k] += int((res or {}).get(k) or 0)
            for it in chunk:
                tg_id_val = it.get("telegram_user_id")
                if tg_id_val is not None:
                    pushed_ids.add(str(tg_id_val))

        report["campaigns"][camp_name] = camp_agg
        report["total_sent_to_ingest"] += camp_agg["submitted"]
        report["created_leads"] += camp_agg["created_leads"]
        report["enrolled_in_campaign"] += camp_agg["enrolled_in_campaign"]
        report["skipped_duplicates"] += camp_agg["skipped_duplicates"]
        report["skipped_non_icp"] += camp_agg["skipped_non_icp"]

    if pushed_file:
        atomic_write_json(
            pushed_file,
            {
                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
                "pushed_ids": sorted(pushed_ids),
            },
        )
    return report


def _build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Mac-only RO daily sync for Timofei's tim.session TG clusters."
    )
    ap.add_argument(
        "--session",
        default=os.environ.get("TIM_TG_SESSION") or DEFAULT_SESSION_PATH,
        help="Path to local macOS tim.session",
    )
    ap.add_argument(
        "--from-jsonl",
        default="",
        help="Load already-collected JSONL records offline (without Telethon) and re-apply strict filtering",
    )
    ap.add_argument(
        "--verify-sites",
        action="store_true",
        help="Verify lead websites/product_links concurrently (8 workers), extract metadata, drop dead sites unless high-intent or personal_channel",
    )
    ap.add_argument(
        "--personalize-llm",
        action="store_true",
        help="Generate deeply personalized Step 1 copy concurrently (6 workers) via LLM with strict validation & fallback",
    )
    ap.add_argument(
        "--msg-limit",
        type=int,
        default=0,
        help="Max messages per group (0 = unlimited within days_back / min_id cursor)",
    )
    ap.add_argument(
        "--full-window",
        action="store_true",
        help="Ignore saved min_id cursors and scan full 90d VIP / 30d Open window",
    )
    ap.add_argument("--vip-days", type=int, default=DEFAULT_VIP_DAYS_BACK)
    ap.add_argument("--open-days", type=int, default=DEFAULT_OPEN_DAYS_BACK)
    ap.add_argument("--hybrid-member-limit", type=int, default=DEFAULT_HYBRID_MEMBER_LIMIT)
    ap.add_argument(
        "--include-extra-business",
        action="store_true",
        help="Also scan extra live RU/EN business/AI/marketing/e-com groups by strict whitelist",
    )
    ap.add_argument("--cursors-file", default=str(DEFAULT_CURSORS_FILE))
    ap.add_argument("--profile-cache", default=str(DEFAULT_PROFILE_CACHE_FILE))
    ap.add_argument("--leads-out", default=str(DEFAULT_LEADS_OUT))
    ap.add_argument("--summary-out", default=str(DEFAULT_SUMMARY_OUT))
    ap.add_argument("--pushed-file", default=str(DEFAULT_PUSHED_FILE))
    ap.add_argument("--delay", type=float, default=DEFAULT_DELAY_SEC)
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Write JSONL/summary locally without pushing to prod",
    )
    ap.add_argument(
        "--push-prod",
        action="store_true",
        help="Push only new icp_match=True @username leads to softugc-v2 Whales EN/RU TG (0 sends)",
    )
    ap.add_argument("--ssh-host", default=DEFAULT_SSH_HOST)
    ap.add_argument("--mcp-url", default="")
    return ap


def _record_identity_key(rec: Mapping[str, Any]) -> str:
    if rec.get("id") not in (None, "", 0):
        return f"id:{rec['id']}"
    return f"u:{str(rec.get('username') or '').strip().lstrip('@').lower()}"


def _run_from_jsonl_cli(args: argparse.Namespace) -> int:
    jsonl_path = Path(str(args.from_jsonl)).expanduser()
    if not jsonl_path.is_file():
        logger.error("JSONL input file not found: %s", jsonl_path)
        return 2

    result = run_from_jsonl_pipeline(
        jsonl_path,
        leads_out=args.leads_out,
        summary_out=args.summary_out,
        verify_sites=bool(args.verify_sites),
        personalize_llm=bool(args.personalize_llm),
    )
    summary = result.get("summary") or {}
    if args.push_prod and not args.dry_run:
        push_report = push_tim_leads_to_prod(
            result.get("icp_records") or [],
            pushed_file=args.pushed_file,
            ssh_host=args.ssh_host,
            mcp_url=args.mcp_url or None,
        )
        summary["push_report"] = push_report
        if args.summary_out:
            atomic_write_json(args.summary_out, summary)
    else:
        summary["push_report"] = {"dry_run": True, "pushed": 0}
        if args.summary_out:
            atomic_write_json(args.summary_out, summary)

    logger.info(
        "tim_session_daily_sync --from-jsonl loaded=%d qualified=%d sites_checked=%d llm=%d fallback=%d push=%s",
        int(summary.get("loaded_total") or 0),
        int(summary.get("final_icp_matched") or 0),
        int(summary.get("sites_checked") or 0),
        int(summary.get("personalized_llm_count") or 0),
        int(summary.get("personalized_fallback_count") or 0),
        summary.get("push_report"),
    )
    return 0


async def _run_live_cli(args: argparse.Namespace) -> int:
    if os.environ.get("CRMTG_VPS_RUNTIME") == "1" or sys.platform != "darwin":
        logger.error(
            "Refusing to run live tim.session sync outside macOS (platform=%s, CRMTG_VPS_RUNTIME=%s)",
            sys.platform,
            os.environ.get("CRMTG_VPS_RUNTIME"),
        )
        return 2

    session_path = str(Path(args.session).expanduser())
    if not (os.path.exists(session_path) or os.path.exists(f"{session_path}.session")):
        logger.error("Local tim.session not found at %s", session_path)
        return 2

    api_id, api_hash = load_tg_credentials()
    client = TelegramClient(session_path, api_id, api_hash)
    result: dict[str, Any] = {}
    try:
        await client.connect()
        result = await collect_tim_groups(
            client,
            cursors_file=args.cursors_file,
            profile_cache_file=args.profile_cache,
            leads_out=args.leads_out,
            summary_out=args.summary_out,
            msg_limit=int(args.msg_limit),
            full_window=bool(args.full_window),
            vip_days_back=int(args.vip_days),
            open_days_back=int(args.open_days),
            hybrid_member_limit=int(args.hybrid_member_limit),
            include_extra_business=bool(args.include_extra_business),
            delay_sec=max(MIN_LIVE_DELAY_SEC, float(args.delay)),
            enforce_min_delay=True,
            session_label=session_path,
        )
    finally:
        await client.disconnect()

    summary = result.get("summary") or {}
    icp_records = list(result.get("icp_records") or [])
    all_records = list(result.get("records") or [])

    if (args.verify_sites or args.personalize_llm) and icp_records:
        if args.verify_sites:
            kept_icp, annotated_icp, site_stats = verify_lead_sites(icp_records)
            summary.update(site_stats)
            ann_map = {_record_identity_key(r): r for r in annotated_icp}
            all_records = [ann_map.get(_record_identity_key(r), r) for r in all_records]
            icp_records = kept_icp
        if args.personalize_llm and icp_records:
            icp_records, pers_stats = personalize_leads_llm(icp_records)
            summary.update(pers_stats)
            pers_map = {_record_identity_key(r): r for r in icp_records}
            all_records = [pers_map.get(_record_identity_key(r), r) for r in all_records]

        summary["totals"] = compute_metrics_from_records(
            all_records,
            int((summary.get("totals") or {}).get("bots_or_deleted_skipped") or 0),
        )
        if args.leads_out:
            atomic_write_jsonl(args.leads_out, all_records)
        if args.summary_out:
            atomic_write_json(args.summary_out, summary)

    if args.push_prod and not args.dry_run:
        push_report = push_tim_leads_to_prod(
            icp_records,
            pushed_file=args.pushed_file,
            ssh_host=args.ssh_host,
            mcp_url=args.mcp_url or None,
        )
        summary["push_report"] = push_report
        if args.summary_out:
            atomic_write_json(args.summary_out, summary)
    else:
        summary["push_report"] = {"dry_run": True, "pushed": 0}
        if args.summary_out:
            atomic_write_json(args.summary_out, summary)

    totals = summary.get("totals") or {}
    logger.info(
        "tim_session_daily_sync status=%s groups=%d humans=%d icp_matched=%d push=%s",
        summary.get("session_status"),
        int(summary.get("groups_scanned") or 0),
        int(totals.get("analyzed_humans") or 0),
        int(totals.get("icp_matched") or 0),
        summary.get("push_report"),
    )
    return 0 if summary.get("session_status") == "ok" else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    load_dotenv_if_allowed()
    args = _build_arg_parser().parse_args(argv)
    if str(args.from_jsonl or "").strip():
        return _run_from_jsonl_cli(args)
    return asyncio.run(_run_live_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
