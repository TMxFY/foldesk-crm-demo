#!/usr/bin/env python3
"""Scrape Telegram message authors + their bios.

The production pipeline uses message authors because they produce more ICP
leads in measured runs. ``--mode members`` is available as an optional source
for groups that expose their participant list.

Usage:
  python3 tg_scrape_posters.py --session <path> --groups token2049official \
      --mode posters --msg-limit 400 --delay 0.5 --output leads.jsonl
"""
import argparse
import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import sys
import time
from typing import Any

logger = logging.getLogger(__name__)

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import Channel, InputPeerChannel, PeerChannel

try:
    from outreach_copy import dm_allowed
    from supply_side import is_platform_or_social_url, is_supply_side
    from tg_enrich_leads import is_spam_shill
    from lead_helpers import first_touch_for
except ImportError:
    from leadgen.outreach_copy import dm_allowed
    from leadgen.supply_side import is_platform_or_social_url, is_supply_side
    from leadgen.tg_enrich_leads import is_spam_shill
    from leadgen.lead_helpers import first_touch_for

_DEFAULT_STATE_DIR = os.environ.get("LEADGEN_STATE_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "data", "leadgen_state"
)
ENTITY_CACHE_PATH = os.path.join(_DEFAULT_STATE_DIR, "entity_cache.json")
PROFILE_CACHE_PATH = os.environ.get(
    "TG_PROFILE_CACHE_PATH", os.path.join(_DEFAULT_STATE_DIR, "profile_cache.json")
)
CURSOR_PATH = os.environ.get(
    "TG_CURSOR_PATH", os.path.join(_DEFAULT_STATE_DIR, "group_cursors.json")
)
HYBRID_MEMBERS_COOLDOWN_SEC = 7 * 86400


def load_json_state(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json_state(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        print(f"# warning: could not save state {path}: {e}", file=sys.stderr)


def load_entity_cache():
    """Load username -> {channel_id, access_hash, title} cache; tolerant of missing/corrupt file."""
    try:
        with open(ENTITY_CACHE_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_entity_cache(cache):
    """Persist entity cache atomically-ish (write tmp + rename)."""
    try:
        os.makedirs(os.path.dirname(ENTITY_CACHE_PATH), exist_ok=True)
        tmp = ENTITY_CACHE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ENTITY_CACHE_PATH)
    except Exception as e:
        print(f"# warning: could not save entity cache: {e}", file=sys.stderr)


async def resolve_entity(
    client,
    group,
    entity_cache,
    *,
    session_key: str = "",
    resolve_delay: float = 0.0,
    resolve_budget: dict | None = None,
):
    """Return an entity usable for get_messages without re-resolving the username.

    Uses per-session cached InputPeerChannel when possible; resolves broadcast
    channels to their linked discussion group (``linked_chat_id``), enforces
    per-session resolve FloodWait cooldowns, and bounds uncached resolves.
    """
    cache_key = f"{session_key}::{group}" if session_key else group
    cached = entity_cache.get(cache_key)
    if cached:
        try:
            return InputPeerChannel(int(cached["channel_id"]), int(cached["access_hash"]))
        except (KeyError, TypeError, ValueError):
            entity_cache.pop(cache_key, None)  # corrupt entry -> drop and re-resolve

    flood_map = entity_cache.setdefault("_resolve_flood_until", {})
    if not isinstance(flood_map, dict):
        flood_map = {}
        entity_cache["_resolve_flood_until"] = flood_map
    flood_key = session_key or "_default"
    flood_until = float(flood_map.get(flood_key, 0) or 0)
    if flood_until > time.time():
        print(
            f"# {group}: skipping uncached resolve (session {flood_key} flood-waited)",
            file=sys.stderr,
        )
        return None

    if resolve_budget is not None:
        max_resolves = int(resolve_budget.get("max", 0) or 0)
        used_before = int(resolve_budget.get("used", 0) or 0)
        if max_resolves > 0 and used_before >= max_resolves:
            print(
                f"# {group}: new-resolve budget ({max_resolves}) reached -> deferring to next run",
                file=sys.stderr,
            )
            return None
        if resolve_delay > 0 and used_before > 0:
            await asyncio.sleep(resolve_delay)
        resolve_budget["used"] = used_before + 1

    try:
        if group.startswith("id") and group[2:].isdigit():
            entity = await client.get_entity(PeerChannel(int(group[2:])))
        else:
            entity = await client.get_entity(group)
    except FloodWaitError as fw:
        wait_sec = int(getattr(fw, "seconds", 0) or 0)
        if wait_sec > 60:
            flood_map[flood_key] = time.time() + wait_sec
            save_entity_cache(entity_cache)
        # Username-resolve rate-limited: skip this group, don't crash the run.
        print(f"# {group}: resolve flood-wait {wait_sec}s -> skip group", file=sys.stderr)
        return None
    except Exception as e:
        print(f"# {group}: get_entity failed: {e}", file=sys.stderr)
        return None

    is_discussion = False
    if getattr(entity, "broadcast", False) and not getattr(entity, "megagroup", False):
        try:
            full = await client(GetFullChannelRequest(entity))
        except FloodWaitError as fw:
            wait_sec = int(getattr(fw, "seconds", 0) or 0)
            if wait_sec > 60:
                flood_map[flood_key] = time.time() + wait_sec
                save_entity_cache(entity_cache)
            print(f"# {group}: full-channel flood-wait {wait_sec}s -> skip group", file=sys.stderr)
            return None
        except Exception as e:
            print(f"# {group}: GetFullChannelRequest failed: {e}", file=sys.stderr)
            return None
        linked_id = getattr(getattr(full, "full_chat", None), "linked_chat_id", None)
        if not linked_id:
            print(f"# {group}: broadcast channel has no linked discussion group -> skip", file=sys.stderr)
            return None
        linked_ent = next(
            (c for c in (getattr(full, "chats", None) or []) if getattr(c, "id", None) == linked_id),
            None,
        )
        if linked_ent is None:
            try:
                linked_ent = await client.get_entity(PeerChannel(int(linked_id)))
            except Exception as e:
                print(f"# {group}: failed to resolve linked discussion {linked_id}: {e}", file=sys.stderr)
                return None
        entity = linked_ent
        is_discussion = True

    is_channel_like = (
        isinstance(entity, Channel)
        or bool(getattr(entity, "megagroup", False))
        or bool(getattr(entity, "broadcast", False))
        or is_discussion
    )
    if (
        is_channel_like
        and getattr(entity, "id", None) is not None
        and getattr(entity, "access_hash", None) is not None
    ):
        entry = {
            "channel_id": entity.id,
            "access_hash": entity.access_hash,
            "title": getattr(entity, "title", None),
        }
        if is_discussion:
            entry["is_discussion"] = True
            entry["source_channel"] = group
        entity_cache[cache_key] = entry
        save_entity_cache(entity_cache)
    return entity

ROLE_PATTERNS = [
    ("Founder", r"\b(founder|co[- ]?founder|ceo|owner|основател\w*|соосновател\w*|создател\w*|предпринимател\w*|бизнесмен\w*)\b"),
    (
        "Marketing",
        r"\b(marketing|growth|cmo|brand|performance|traffic|pr\b|media\s*buy\w*|mediabuy\w*|affiliate|seo\b|"
        r"маркет\w*|арбитраж\w*|медиаба[йи]\w*|трафик\w*|продюсер\w*|рекламн\w+\s+агентств\w*)\b",
    ),
    ("Community", r"\b(community|moderator|модератор\w*|комьюнити)\b"),
    ("Dev", r"\b(developer|dev\b|engineer|solidity|blockchain dev|разработ\w*|программист\w*|fullstack|cto)\b"),
    ("Investor", r"\b(investor|vc\b|venture|fund\b|инвестор\w*|фонд)\b"),
    ("Creator/KOL", r"\b(creator|kol\b|influencer|блогер\w*|контент\w*|ambassador)\b"),
    ("Trader", r"\b(trader|trading|трейдер\w*)\b"),
]
ICP_KEYWORDS = re.compile(
    r"\b(web3|crypto|blockchain|token|defi|nft|gamefi|gaming|launchpad|exchange|"
    r"wallet|dao|dapp|metaverse|airdrop|memecoin|staking|ton\b|miniapp\w*|mini\s*app\w*|"
    r"saas|b2b|d2c|ecom\w*|e-com\w*|shopify|wildberries|ozon|wb\b|вб\b|озон|"
    r"prop\s*trad\w*|funded\s+trad\w*|igaming|gambl\w*|betting|"
    r"ai\s*app\w*|ai\s*agent\w*|agentic|нейросет\w*|ии[\s-]агент\w*|"
    r"крипт\w*|токен\w*|блокчейн\w*|бирж\w*|кошел\w*|проп\w*|маркетплейс\w*)\b",
    re.IGNORECASE,
)
LINK_RE = re.compile(r"(https?://[^\s]+|t\.me/[^\s]+|www\.[^\s]+)")
SELL_ROLES = {"Founder", "Marketing"}
PRODUCT_BUYER_SIGNAL_RE = re.compile(
    r"(?:\b(?:"
    r"founder|co[- ]?founder|ceo|cmo|coo|cto|owner|managing\s+partner|partner\s+at|"
    r"head\s+of\s+(?:growth|marketing|ua|performance|digital|user\s+acquisition)|"
    r"vp\s+(?:growth|marketing)|growth\s+lead|marketing\s+director|"
    r"building|built|maker\s+of|creator\s+of|launched|launching|"
    r"saas|b2b|d2c|dtc|ecom|e-com|shopify|wildberries|ozon|"
    r"mobile\s+app|ios\s+app|android\s+app|web\s+app|chrome\s+extension|"
    r"our\s+(?:app|product|platform|startup|tool|protocol|exchange|agency|studio|brand)|"
    r"mrr|arr|paid\s+users|signups|roas|roi|cac|ltv|"
    r"defi|ton|web3|prop\s*trading|igaming|"
    r"основател\w*|соосновател\w*|владелец\w*|руководител\w*|директор\s+по\s+маркетинг\w*|"
    r"строю|строим|делаю\s+продукт|делаем\s+продукт|запустил\w*|развили|"
    r"наш\s+(?:сервис|продукт|стартап|бренд|магазин)|наше\s+приложени\w*|мое\s+агентств\w*|"
    r"трафик\s+под\s+ключ|арбитраж\w*\s+команд\w*|медиабай\w*\s+команд\w*"
    r")\b)",
    re.IGNORECASE,
)

# Stage 1 Pre-LLM Hard Drop ($0)
_HARD_DROP_OFM_RE = re.compile(
    r"\b(?:onlyfans|ofm|ofm\s*agenc\w*|модельн\w*\s+агентств\w*\s+onlyfans|онлифанс)\b",
    re.IGNORECASE,
)
_HARD_DROP_JOB_SEEKER_RE = re.compile(
    r"(?:\[for\s*hire\]|\bfor\s+hire\b|\bopen\s+to\s+work\b|\blooking\s+for\s+(?:a\s+)?(?:job|work|role|position)\b|"
    r"\bseeking\s+(?:a\s+)?(?:job|role|internship)\b|#резюме|#ищу_?работу|"
    r"\bищу\s+работу\b|\bв\s+поиске\s+работ\w*\b|\bищу\s+стажировк\w*\b|\bрезюме\b|\bcv\s*[:\-]|"
    r"\bjunior\s+(?:dev|developer|qa|analyst|designer|marketer)\b|\bintern\b|\bстудент\w*\b|\bstudent\b)",
    re.IGNORECASE,
)
_HARD_DROP_CRYPTO_RE = re.compile(
    r"(?:\bкрипто[\s-]*сигнал\w*\b|\bсигнал\w*\s+(?:крипт\w*|фьюч\w*|трейд\w*)\b|\btrading\s+signals\b|"
    r"\bcrypto\s+signals\b|\bfutures\s+trader\b|\bscalp(?:er|ing)\b|\bскальпинг\w*\b|\bфьючерс\w*\b|"
    r"\bобменник\w*\b|\bобмен\s+(?:крипт\w*|валют\w*|usdt)\b|\bp2p[\s-]*(?:обмен|арбитраж|трейд)\w*\b|"
    r"\bлонг\s*/\s*шорт\b|\blong\s*/\s*short\b)",
    re.IGNORECASE,
)
_HARD_DROP_SUPPORT_RE = re.compile(
    r"(?:\bcustomer\s+support\b|\btech\s+support\b|\bсаппорт\b|\bтехподдержк\w*\b|"
    r"\bменеджер\s+поддержк\w*\b|\bоператор\s+чат\w*\b)",
    re.IGNORECASE,
)
_HARD_DROP_FREELANCER_RE = re.compile(
    r"(?:\bмонтаж[её]р\w*\b|\bсценарист\w*\b|\bugc[\s-]*креатор\w*\b|\bрилсмейкер\w*\b|"
    r"\bfreelance\s+(?:video|editor|creator|writer|designer|marketer|dev|developer)\b|"
    r"\bfreelancer\b|\bфрилансер\b|\bтаргетолог\w*\b|\bвидеомонтаж\w*\s+на\s+заказ\b)",
    re.IGNORECASE,
)
_HARD_DROP_NONBIZ_DEV_RE = re.compile(
    r"(?:\b(?:software|ml|ai|backend|frontend|full[\s-]*stack|mobile|ios|android|devops|qa|test)\s+(?:engineer|developer|dev)\b|"
    r"\b(?:swe|sde|devops|qa\s*engineer|coder|programmer)\b|"
    r"\b(?:программист\w*|разработчик\w*|верстальщик\w*|тестировщик\w*|дизайнер\w*|аналитик\s+данных)\b)",
    re.IGNORECASE,
)
_COMMERCIAL_OVERRIDE_RE = re.compile(
    r"(?:\b(?:founder|co[- ]?founder|ceo|cmo|coo|owner|indie\s*hacker|solopreneur|"
    r"building|built|launched|saas|my\s+product|our\s+product|my\s+app|our\s+app|"
    r"startup|agency|studio|company|brand|"
    r"основател\w*|соосновател\w*|владелец|предпринимател\w*|руководител\w*|"
    r"агентств\w*|студи[яи]|команд\w*|продукт|сервис|стартап|бизнес|интернет[\s-]магазин|"
    r"селле[рр]\w*|wb|ozon|shopify|ecom|арбитраж\w*\s+команд\w*|медиаба[йи]\w*)\b)",
    re.IGNORECASE,
)
_DIRECT_UGC_COMPETITOR_RE = re.compile(
    r"\b(?:arcads|makeugc|creatify|reelfarm|heygen|synthesia|captions\.ai)\b",
    re.IGNORECASE,
)
_AGENCY_HANDLE_RE = re.compile(
    r"(?<![.\w])@[a-z0-9_]*(?:agency|media|traffic|studio)[a-z0-9_]*\b",
    re.IGNORECASE,
)
_MARKETING_AGENCY_RE = re.compile(
    r"(?:\b(?:marketing|digital|seo|performance|growth|traffic|media\s*buy\w*|mediabuy\w*|leadgen|outreach|pr)\s+"
    r"(?:agenc\w*|studio|group|team|company)\b|"
    r"\b(?:mb\s+team|we\s+are\s+mb)\b|"
    r"\b(?:media\s*buy(?:er|ing)|mediabuy(?:er|ing))\b|"
    r"\b(?:рекламн\w*|маркетингов\w*|диджитал|digital|seo|перформанс|performance|трафик|см[мm])\s*"
    r"(?:агентств\w*|студи[яи]|команд\w*|клуб\w*)\b|"
    r"\b(?:трафик\s+и\s+маркетинг\w*|маркетинг\w*\s+и\s+трафик\w*)\b|"
    r"\b(?:медиаба[йи]нг\w*\s+(?:агентств\w*|команд\w*)|арбитражн\w*\s+команд\w*|продюсерск\w*\s+центр\w*)\b|"
    r"(?<![.\w])@[a-z0-9_]*(?:agency|media|traffic|studio)[a-z0-9_]*\b)",
    re.IGNORECASE,
)
_SOLO_OR_EXPLICIT_NON_CLIENT_AGENCY_RE = re.compile(
    r"(?:\bfreelancer\b|\bтолько\s+ugc\b|\bugc\s+agenc\w*\b|\bclipping\s+agenc\w*\b|\brecruiting\s+agenc\w*\b)",
    re.IGNORECASE,
)
INTENT_BUYER_RE = re.compile(
    r"(?:\b(?:ищу|ищем|нужен|нужна|нужны|нужно|посоветуйте|кто\s+делает|кто\s+ль[её]т|подскажите\s+подрядчика)\b"
    r"[\s\S]{0,60}"
    r"\b(?:ugc|югс|рилс|reels|shorts|шортс|тикток|tiktok|трафик\w*|креатив\w*|таргетолог\w*|лид\w*|контент[\s-]*завод\w*|видеопродакшн\w*|ai[\s-]*видео|нейровидео)\b"
    r"|\bкто\s+делает\b.{0,45}\b(?:видео|ролик\w*|клип\w*|рилс|ugc|креатив\w*)"
    r"|\bпосоветуйте\b.{0,45}(?:агентств\w*|продакшн\w*|креатив\w*|смm\w*|смм\w*|маркетинг\w*)"
    r"|\bпродвижен\w*\s+апк\w*"
    r"|\bphone\s+farm\b[\s\S]{0,65}\b(?:tiktok|instagram|reels|usa)\b"
    r"|\brun\b.{0,30}\b(?:tiktok|instagram|reels)\s+accounts?\b"
    r"|\b(?:looking\s+for|need|hiring|seeking|anyone\s+doing|recommend)\b[\s\S]{0,50}"
    r"\b(?:ugc|short[\s-]*form|reels|tiktok|creative\s+strategist|ai\s+video|media\s+buy\w*|paid\s+social|user\s+acquisition)\b)",
    re.IGNORECASE,
)
WHALE_SCALE_SIGNAL_RE = re.compile(
    r"(?:\b(?:cmo|ceo|vp|head\s+of\s+(?:growth|marketing)|co[- ]?founder|founder|owner|managing\s+partner)\b|"
    r"\b(?:exchange|wallet|defi|protocol|raised|series\s+[a-c]|seed\s+round|arr|mrr|\$\d+[mk]|(?:7|8|9)[\s-]+figures?)\b|"
    r"\b(?:маркетинг[\s-]*директор|директор\s+по\s+маркетинг\w*|владелец|соосновател\w*|бирж\w*|кошел\w*)\b)",
    re.IGNORECASE,
)
ECOM_SIGNAL_RE = re.compile(r"\b(?:ecom|e-com|d2c|dtc|shopify|wildberries|ozon|wb|вб|озон|селлер\w*|бренд)\b", re.I)
WEB3_ALIVE_SIGNAL_RE = re.compile(r"\b(?:web3|defi|ton|miniapp\w*|mini\s*app\w*|blockchain|crypto|exchange|wallet|bybit|okx)\b", re.I)
AI_APP_SIGNAL_RE = re.compile(r"\b(?:saas|ai\s*app\w*|ai[\s-]*agent\w*|agentic|mobile\s*app|ios|android|subscription\s*app)\b", re.I)

_BARE_DOMAIN_RE = re.compile(
    r"\b(?<![@\w.-])[a-z0-9][a-z0-9-]{1,62}\.(?:com|io|ai|app|co|ru|net|org|gg|xyz|pro|dev|so|tech|group)\b",
    re.IGNORECASE,
)
_BARE_DOMAIN_EXCLUDED = frozenset(
    {
        "t.me",
        "telegram.me",
        "instagram.com",
        "tiktok.com",
        "youtube.com",
        "linkedin.com",
        "facebook.com",
        "x.com",
        "twitter.com",
        "gmail.com",
        "mail.ru",
        "yandex.ru",
    }
)
_TRADER_COMMERCIAL_OVERRIDE_RE = re.compile(
    r"\b(?:ecom|e-com|d2c|dtc|shopify|(?:7|8|9)[\s-]+figures?|phone\s+farm|tiktok|instagram|smm|"
    r"media\s*buy\w*|founder|ceo|owner|agenc\w*)\b",
    re.IGNORECASE,
)
_HARD_DROP_RELOCATION_CONSULTING_OFFLINE_RE = re.compile(
    r"(?:\b(?:startup\s+relocation|relocation\s+to|внж|стартап[\s-]+виз\w*)\b"
    r"|\b(?:yacht\s+charters?|maldives|tourism|mice)\b"
    r"|\bserbinovy\s+consulting\b)",
    re.IGNORECASE,
)
_HARD_DROP_GENERIC_CONSULTING_RE = re.compile(r"\bconsulting\b", re.IGNORECASE)
_CONSULTING_ALLOW_TECH_MARKETING_RE = re.compile(
    r"\b(?:marketing|growth|seo|ai|saas|ecom|e-com|e-?commerce|d2c|dtc|ugc|media\s*buy\w*|traffic|performance|fintech|маркетинг\w*)\b",
    re.IGNORECASE,
)
_HARD_DROP_OOO_SALE_RE = re.compile(
    r"(?:\bнужно\s+ооо\b|\bпродам\s+ооо\b|\bготовое\s+ооо\b)",
    re.IGNORECASE,
)
_HARD_DROP_FARM_INFRA_VENDOR_RE = re.compile(
    r"\b(?:remote\s+iphone\s+rental|iphone\s+rental|phone\s+farm\s+rental|genboxphone\s+vendor|sell(?:ing)?\s+phone\s+farms?)\b",
    re.IGNORECASE,
)
_FARM_BUYER_ASK_RE = re.compile(
    r"\b(?:need|looking\s+for|set\s+up|want\s+to\s+(?:buy|rent)|before\s+ordering)\b",
    re.IGNORECASE,
)
_HARD_DROP_FREE_PET_PROJECT_RE = re.compile(
    r"(?:\bfree\s+(?:tts\s+)?always\b|\bto\s+be\s+paid\s+by\s+sponsors\b)",
    re.IGNORECASE,
)
_HARD_DROP_SOLO_CONSULTANT_COURSE_RE = re.compile(
    r"(?:обучение\s+по\s+нейросетям|пользоваться\s+нейронками\s+научу|о\s+росте\s+без\s+хаоса|канал\s+.{0,25}\s+о\s+росте)",
    re.IGNORECASE,
)


def extract_links(text):
    return list(dict.fromkeys(LINK_RE.findall(text))) if text else []


def extract_product_links(text):
    if not text:
        return []
    out = []
    seen_low = set()
    for raw in extract_links(text):
        cleaned = raw.rstrip(".,;:!?)\"'>]")
        low = cleaned.lower()
        if low.startswith("t.me/") or is_platform_or_social_url(cleaned):
            continue
        host = low.split("://", 1)[-1].split("/", 1)[0].removeprefix("www.")
        if host in _BARE_DOMAIN_EXCLUDED:
            continue
        if low not in seen_low:
            seen_low.add(low)
            seen_low.add(host)
            out.append(cleaned)
    masked = LINK_RE.sub(" ", text)
    for dom in _BARE_DOMAIN_RE.findall(masked):
        low_dom = dom.lower()
        if low_dom in _BARE_DOMAIN_EXCLUDED or is_platform_or_social_url(low_dom):
            continue
        if low_dom not in seen_low:
            seen_low.add(low_dom)
            out.append(dom)
    return out


def has_buyer_intent(sample: str) -> bool:
    """Detect explicit demand for UGC / traffic / creatives / reels / video production in chat message."""
    s = (sample or "").strip()
    if not s or len(s) < 10:
        return False
    return bool(INTENT_BUYER_RE.search(s))


def detect_buyer_type(bio: str, sample: str = "") -> str:
    """Classify business buyer archetype (agency / web3 / ecom / ai_app / saas_b2b / intent / buyer)."""
    combined = f"{bio or ''}\n{sample or ''}".strip()
    if not combined:
        return "buyer"
    if _MARKETING_AGENCY_RE.search(combined) and not _SOLO_OR_EXPLICIT_NON_CLIENT_AGENCY_RE.search(combined):
        return "agency"
    if has_buyer_intent(sample):
        return "intent"
    if WEB3_ALIVE_SIGNAL_RE.search(combined):
        return "web3"
    if ECOM_SIGNAL_RE.search(combined):
        return "ecom"
    if AI_APP_SIGNAL_RE.search(combined):
        return "ai_app"
    if re.search(r"\b(?:b2b|saas|startup|стартап|сервис)\b", combined, re.I):
        return "saas_b2b"
    return "buyer"


_HARD_DROP_OFM_CONTEXT_RE = re.compile(
    r"\b(?:onlyfans|ofm|онлифанс|офм)\b",
    re.IGNORECASE,
)
_HARD_DROP_OF_EXACT_RE = re.compile(r"\b(?:OF|ОФ)\b")
_HARD_DROP_OFM_VA_ROLE_RE = re.compile(
    r"\b(?:va|v\.a\.|virtual\s+assistant|chatter\w*|чаттер\w*|account\s+manager|"
    r"model\s+manager|chat\s+operator|виртуальн\w*\s+ассистент\w*|"
    r"менеджер\w*\s+(?:модел\w*|анкет\w*|аккаунт\w*|ofm|onlyfans)|"
    r"оператор\w*\s+(?:чат\w*|анкет\w*)|manager)\b",
    re.IGNORECASE,
)
_HARD_DROP_OF_LOWER_PROXIMAL_RE = re.compile(
    r"(?:\b(?:of|оф)\s+(?:va|v\.a\.|chatter\w*|чаттер\w*|account\s+manager|agenc\w*|модел\w*)"
    r"|\b(?:va|v\.a\.|chatter\w*|чаттер\w*|account\s+manager)\s+(?:for|at|in|для)\s+(?:of|оф)\b)",
    re.IGNORECASE,
)
_EXPLICIT_REVSHARE_ONLY_RE = re.compile(
    r"(?:\b(?:only\s+(?:on\s+|for\s+|via\s+)?(?:rev[\s-]?share|revenue\s+share|cpa|commission)|"
    r"(?:rev[\s-]?share|revenue\s+share|cpa|commission)\s+only|"
    r"pure\s+rev[\s-]?share|100%\s*rev[\s-]?share)\b"
    r"|(?:только\s+(?:за\s+|на\s+|по\s+)?(?:процент\w*|%|rev[\s-]?share|revenue\s+share|cpa|комисси\w*))"
    r"|(?:\bбез\s+(?:фикса|фиксированной\s+оплаты)\b)"
    r"|(?:\b(?:no\s+(?:fixed\s+(?:fee|budget|pay|price)|retainer)|without\s+(?:fixed\s+fee|retainer))\b"
    r"[\s\S]{0,60}\b(?:rev[\s-]?share|revenue\s+share|cpa|commission)\b)"
    r"|(?:\b(?:rev[\s-]?share|revenue\s+share|cpa|commission)\b[\s\S]{0,60}"
    r"\b(?:no\s+(?:fixed\s+(?:fee|budget|pay|price)|retainer|upfront)|without\s+(?:fixed\s+fee|retainer))\b))",
    re.IGNORECASE,
)
_INDIE_OR_SOLO_DEV_RE = re.compile(
    r"\b(?:indie\s*(?:dev|developer|hacker|maker)|solo\s*(?:dev|developer|founder|maker)|"
    r"инди[\s-]*(?:разработ\w*|хакер\w*)|соло[\s-]*(?:разработ\w*|фаундер\w*))\b",
    re.IGNORECASE,
)
_REVSHARE_MENTION_RE = re.compile(
    r"(?:\b(?:rev[\s-]?share|revenue\s+share|commission\s+basis)\b|(?:\bза\s+(?:процент\w*|%))|(?:\bтолько\s+процент\w*\b))",
    re.IGNORECASE,
)
_EXPLICIT_PAID_BUDGET_RE = re.compile(
    r"(?:"
    r"\$\s*[1-9]\d{2,}(?:,\d{3})*(?:\s*[kк])?"
    r"|(?:\$\s*[1-9](?:\.\d+)?\s*[kк]\b)"
    r"|\b[1-9]\d*(?:[\s.,]\d+)?\s*[kк]\s*(?:\$|usd|руб|rub|₽)"
    r"|\b[1-9]\d{4,}\s*(?:руб\w*|rub|₽)"
    r"|(?<!no\s)(?<!without\s)(?<!not\s)(?<!без\s)\b(?:retainer|ретейнер)\b\s*(?:\+|plus|and|и)"
    r"|(?<!no\s)(?<!without\s)(?<!not\s)(?<!без\s)\b(?:fixed\s+(?:fee|pay|budget)|фикс)\s*\+"
    r"|\bpaid\s+budget\b|\bплатный\s+бюджет\b"
    r")",
    re.IGNORECASE,
)
_NIGERIA_GEO_RE = re.compile(
    r"(?:\b(?:nigeria|nigerian|lagos|abuja)\b|🇳🇬)",
    re.IGNORECASE,
)
_NIGERIA_FREELANCE_ROLE_RE = re.compile(
    r"\b(?:freelanc\w*|smm|social\s+media\s+(?:manager|market\w*)|graphic\s+design\w*|"
    r"designer|video\s+edit\w*|content\s+creat\w*|ugc\s+creat\w*|copywrit\w*|"
    r"virtual\s+assistant|\bva\b|dm\s+for\s+work|open\s+to\s+work|looking\s+for\s+work|"
    r"digital\s+market\w*|community\s+manager|moderator|shill\w*|фриланс\w*|дизайнер\w*)\b",
    re.IGNORECASE,
)
_HARD_ZERO_BUDGET_RE = re.compile(
    r"(?:\bno\s+budget\b|\bzero\s+budget\b|\$0\s+budget\b|\bbudget\s*[:=]?\s*\$?0\b|"
    r"\bна\s+халяву\b|\bнет\s+бюджета\b|\bбез\s+бюджета\b|\bнулевой\s+бюджет\b)",
    re.IGNORECASE,
)
_FREEBIE_ASK_RE = re.compile(
    r"(?:\blooking\s+for\s+free\b(?!\s+(?:tier|plan|trial|users?|accounts?))|"
    r"\bwork\s+for\s+free\b(?!\s+(?:tier|plan|users?|accounts?|trials?))|"
    r"\bdo\s+it\s+for\s+free\b|\bfor\s+free\s+(?:promo|ugc|reels|marketing|traffic)\b|"
    r"\bбесплатно\b|\bищу\s+бесплатн\w*\b|\bработа\w*\s+бесплатно\b)",
    re.IGNORECASE,
)
_OWN_PAID_PRODUCT_RE = re.compile(
    r"(?:\b(?:saas|b2b|d2c|dtc|ecom|e-com|shopify|wildberries|ozon|mrr|arr|paid\s+users|"
    r"agency|agenc\w*|интернет[\s-]магазин\w*|агентств\w*|наш\s+(?:сервис|продукт|бренд))\b"
    r"|\$\s*[1-9]\d{2,}|[1-9]\d{4,}\s*(?:руб\w*|rub|₽))",
    re.IGNORECASE,
)

_PROFILE_EMOJI_RE = re.compile(
    r"[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]"
)
_NON_HUMAN_NAME_WORD_RE = re.compile(
    r"(?:\b(?:agency|studio|official|channel|signals?|crypto|shop|store|bot|manager|"
    r"pr|support|admin|news|media|club|group|team|service|services|marketing|trading|"
    r"exchange|wallet|casino|betting|escrow|garant|гарант|канал|агентство|студия|"
    r"крипто|сигналы|магазин|бот|поддержка|менеджер|официальн\w*|реклам\w*|обменник)\b|"
    r"24\s*/\s*7)",
    re.IGNORECASE,
)
_NAME_DOMAIN_OR_URL_RE = re.compile(
    r"(?:https?://|t\.me/|www\.|@[a-z0-9_]{3,}|"
    r"\b[a-z0-9-]+\.(?:com|io|ai|app|ru|org|net|co|me|xyz|pro|dev|shop|store|gg)\b)",
    re.IGNORECASE,
)
_STRONG_WHALE_EVIDENCE_RE = re.compile(
    r"\b(?:raised|series\s+[a-c]|seed\s+round|arr|mrr|\$\d+[mk]|exchange|wallet|protocol|бирж\w*)\b",
    re.IGNORECASE,
)


def anti_icp_hard_drop_reason(
    profile_text: str,
    sample: str = "",
    *,
    commercial_text: str = "",
) -> str:
    """Detect Timofei's 3 hard anti-ICP patterns ($0 drop before LLM)."""
    combined = "\n".join(p.strip() for p in (profile_text or "", sample or "") if p and p.strip()).strip()
    if not combined:
        return ""
    if (
        (_HARD_DROP_OFM_CONTEXT_RE.search(combined) or _HARD_DROP_OF_EXACT_RE.search(combined))
        and _HARD_DROP_OFM_VA_ROLE_RE.search(combined)
    ) or _HARD_DROP_OF_LOWER_PROXIMAL_RE.search(combined):
        return "hard_drop:ofm_va"

    comm_blob = commercial_text or combined
    has_paid_product_or_agency = bool(
        extract_product_links(comm_blob)
        or (_OWN_PAID_PRODUCT_RE.search(comm_blob) and _COMMERCIAL_OVERRIDE_RE.search(comm_blob))
        or _MARKETING_AGENCY_RE.search(comm_blob)
    )
    if _NIGERIA_GEO_RE.search(combined) and _NIGERIA_FREELANCE_ROLE_RE.search(combined):
        return "hard_drop:freebie_freelancer"
    if _HARD_ZERO_BUDGET_RE.search(combined) and not _EXPLICIT_PAID_BUDGET_RE.search(combined):
        return "hard_drop:freebie_freelancer"
    if _FREEBIE_ASK_RE.search(combined) and not has_paid_product_or_agency:
        return "hard_drop:freebie_freelancer"

    has_revshare_only = bool(_EXPLICIT_REVSHARE_ONLY_RE.search(combined)) or (
        bool(_INDIE_OR_SOLO_DEV_RE.search(combined)) and bool(_REVSHARE_MENTION_RE.search(combined))
    )
    if has_revshare_only and not _EXPLICIT_PAID_BUDGET_RE.search(combined):
        return "hard_drop:revshare_cpa_only"
    return ""


def _is_real_human_name(first_name: str = "", last_name: str = "") -> bool:
    full_name = " ".join(p.strip() for p in (first_name or "", last_name or "") if p and p.strip()).strip()
    if len(full_name) < 2:
        return False
    letters = [ch for ch in full_name if ch.isalpha()]
    if len(letters) < 2:
        return False
    if _NAME_DOMAIN_OR_URL_RE.search(full_name):
        return False
    if _NON_HUMAN_NAME_WORD_RE.search(full_name):
        return False
    special_or_emoji = sum(
        1
        for ch in full_name
        if _PROFILE_EMOJI_RE.match(ch) or (not ch.isalnum() and ch not in " -'’.")
    )
    if special_or_emoji > 2:
        return False
    upper_count = sum(1 for ch in letters if ch.isupper())
    if all(ch.isupper() for ch in letters):
        return False
    if len(letters) >= 6 and (upper_count / len(letters)) >= 0.80:
        return False
    return True


def score_tg_profile_signals(
    first_name: str = "",
    last_name: str = "",
    bio: str = "",
    premium: bool = False,
) -> dict[str, object]:
    """Evaluate profile green flags and 0..100 quality score for TG lead qualification."""
    flags: list[str] = []
    score = 35

    if _is_real_human_name(first_name, last_name):
        flags.append("real_human_name")
        score += 25
    else:
        score -= 20

    if bool(premium):
        flags.append("tg_premium")
        score += 20

    bio_text = (bio or "").strip()
    if bio_text:
        bio_letters = [ch for ch in bio_text if ch.isalpha()]
        if len(bio_letters) >= 5:
            upper_ratio = sum(1 for ch in bio_letters if ch.isupper()) / len(bio_letters)
            if upper_ratio < 0.40:
                flags.append("bio_not_caps")
                score += 10
            else:
                score -= 20

        emoji_hits = _PROFILE_EMOJI_RE.findall(bio_text)
        if not emoji_hits:
            flags.append("bio_no_emoji")
            score += 10
        else:
            score -= min(20, 10 + 5 * max(0, len(emoji_hits) - 1))

    score = max(0, min(100, int(score)))
    return {
        "profile_green_flags": flags,
        "profile_quality_score": score,
        "avatar_visual_check_note": "check_no_lightning_fire_effects",
    }


def is_hard_dropped_profile(
    bio: str,
    sample: str = "",
    personal_channel_text: str = "",
) -> tuple[bool, str]:
    """Deterministic $0 pre-LLM hard drop for non-buyers before scoring."""
    profile_text = f"{bio or ''}\n{personal_channel_text or ''}".strip()
    combined = f"{profile_text}\n{sample or ''}".strip()
    if not combined:
        return False, ""
    anti_icp_reason = anti_icp_hard_drop_reason(profile_text, sample or "", commercial_text=combined)
    if anti_icp_reason:
        return True, anti_icp_reason
    if _HARD_DROP_OFM_RE.search(combined):
        return True, "hard_drop:ofm"
    if _HARD_DROP_JOB_SEEKER_RE.search(combined) and not has_buyer_intent(sample):
        return True, "hard_drop:job_seeker"
    if _HARD_DROP_CRYPTO_RE.search(combined):
        return True, "hard_drop:retail_crypto_signals"
    if _HARD_DROP_SUPPORT_RE.search(profile_text):
        return True, "hard_drop:support"
    if _DIRECT_UGC_COMPETITOR_RE.search(profile_text) and _COMMERCIAL_OVERRIDE_RE.search(profile_text):
        # Founder/employee at a direct AI UGC SaaS tool -> competitor, unless buying traffic
        if not has_buyer_intent(sample):
            return True, "hard_drop:direct_competitor"

    if not has_buyer_intent(sample):
        if (
            _HARD_DROP_RELOCATION_CONSULTING_OFFLINE_RE.search(profile_text)
            or _HARD_DROP_OOO_SALE_RE.search(combined)
            or (
                _HARD_DROP_GENERIC_CONSULTING_RE.search(profile_text)
                and not _CONSULTING_ALLOW_TECH_MARKETING_RE.search(combined)
            )
        ):
            return True, "hard_drop:relocation_consulting_offline"
        if _HARD_DROP_FARM_INFRA_VENDOR_RE.search(profile_text) or (
            _HARD_DROP_FARM_INFRA_VENDOR_RE.search(combined)
            and not _FARM_BUYER_ASK_RE.search(sample or "")
        ):
            return True, "hard_drop:farm_infra_vendor"
        if _HARD_DROP_FREE_PET_PROJECT_RE.search(combined):
            return True, "hard_drop:free_pet_project"
        if _HARD_DROP_SOLO_CONSULTANT_COURSE_RE.search(combined):
            return True, "hard_drop:solo_consultant_course"

    has_commercial = bool(
        _COMMERCIAL_OVERRIDE_RE.search(profile_text)
        or extract_product_links(profile_text)
        or _MARKETING_AGENCY_RE.search(profile_text)
        or has_buyer_intent(sample)
    )
    if _HARD_DROP_FREELANCER_RE.search(profile_text):
        non_handle_agency = bool(
            _MARKETING_AGENCY_RE.search(_AGENCY_HANDLE_RE.sub("", profile_text))
        )
        is_team_or_buyer = bool(non_handle_agency or has_buyer_intent(sample))
        if not is_team_or_buyer:
            return True, "hard_drop:solo_freelancer"
    if _HARD_DROP_NONBIZ_DEV_RE.search(profile_text) and not has_commercial:
        return True, "hard_drop:non_commercial_dev"
    return False, ""


def classify_tier(
    bio: str,
    role: str,
    sample: str = "",
    *,
    buyer_type: str = "",
    intent_priority: str = "normal",
    personal_channel_text: str = "",
    profile_quality_score: int | None = None,
) -> str:
    """Split passed leads into tier1_whale (>= $5k/mo potential) vs tier2_mass ($1.5-2.5k/mo & mid)."""
    combined = f"{bio or ''}\n{personal_channel_text or ''}\n{sample or ''}".strip()
    btype = buyer_type or detect_buyer_type(f"{bio or ''}\n{personal_channel_text or ''}", sample)
    if profile_quality_score is not None and profile_quality_score < 40:
        has_hard_scale = bool(
            _STRONG_WHALE_EVIDENCE_RE.search(combined) and extract_product_links(combined)
        )
        if not has_hard_scale:
            return "tier2_mass"
    if intent_priority == "high" and WHALE_SCALE_SIGNAL_RE.search(combined):
        return "tier1_whale"
    if btype == "agency" and (
        re.search(r"\b(?:founder|ceo|owner|partner|основател\w*|владелец|директор)\b", combined, re.I)
        or WHALE_SCALE_SIGNAL_RE.search(combined)
    ):
        return "tier1_whale"
    if role == "Founder" and (WHALE_SCALE_SIGNAL_RE.search(combined) or extract_product_links(combined)):
        return "tier1_whale"
    if role == "Trader" and _TRADER_COMMERCIAL_OVERRIDE_RE.search(combined) and WHALE_SCALE_SIGNAL_RE.search(combined):
        return "tier1_whale"
    if btype == "web3" and re.search(r"\b(?:exchange|wallet|defi|ton|protocol|ceo|founder|cmo)\b", combined, re.I):
        return "tier1_whale"
    return "tier2_mass"


def categorize(bio):
    if not bio:
        return "Unknown"
    low = bio.lower()
    for role, pat in ROLE_PATTERNS:
        if re.search(pat, low, re.IGNORECASE):
            return role
    if ICP_KEYWORDS.search(bio):
        return "Project/Web3"
    return "Other"


def is_match(
    bio,
    role,
    sample="",
    *,
    personal_channel_text="",
    allow_marketing_agencies: bool = True,
):
    """3-stage buyer/product admission gate (Hard Drop -> Intent/Personal Channel -> Universal Buyer Fit)."""
    effective_bio = "\n".join(p.strip() for p in [bio or "", personal_channel_text or ""] if p and p.strip())
    snippet = (sample or "").strip()
    combined = f"{effective_bio}\n{snippet}".strip()
    if not combined or is_spam_shill(combined):
        return False
    dropped, _drop_reason = is_hard_dropped_profile(bio or "", snippet, personal_channel_text or "")
    if dropped:
        return False

    buyer_type = detect_buyer_type(effective_bio, snippet)
    intent_hit = has_buyer_intent(snippet)
    if intent_hit:
        return True

    trader_override = role == "Trader" and bool(_TRADER_COMMERCIAL_OVERRIDE_RE.search(combined))
    if role in {"Investor", "Community", "Creator/KOL", "Dev", "Trader"} and buyer_type != "agency" and not trader_override:
        return False

    # Allow legitimate marketing / SEO / performance / mediabuy agencies (white-label SoftUGC ICP),
    # while blocking solo freelancers, clippers, and other supply-side patterns.
    if not (allow_marketing_agencies and buyer_type == "agency"):
        if is_supply_side(combined):
            return False
    elif _SOLO_OR_EXPLICIT_NON_CLIENT_AGENCY_RE.search(combined):
        return False

    product_links = extract_product_links(effective_bio) or extract_product_links(snippet)
    has_signal = bool(PRODUCT_BUYER_SIGNAL_RE.search(combined))
    eff_role = "Marketing" if (allow_marketing_agencies and buyer_type == "agency") else role

    if (
        eff_role in SELL_ROLES
        or (trader_override and (has_signal or bool(product_links) or buyer_type in {"ecom", "ai_app", "saas_b2b", "agency"}))
    ) and (
        product_links or has_signal or buyer_type in {"agency", "web3", "ecom", "ai_app", "saas_b2b"}
    ) and (len(effective_bio) >= 12 or len(snippet) >= 24):
        return True
    if product_links and (has_signal or bool(ICP_KEYWORDS.search(combined))):
        return True
    if (personal_channel_text or "").strip() and (has_signal or bool(product_links)):
        return True
    return False


async def fetch_personal_channel_context(
    client,
    personal_chat_id: int | None,
    *,
    max_posts: int = 3,
) -> str:
    """Fetch title, description, and recent posts from a user's linked personal Telegram channel."""
    if not client or not personal_chat_id:
        return ""
    parts: list[str] = []
    try:
        ch_ent = await client.get_entity(PeerChannel(int(personal_chat_id)))
    except FloodWaitError:
        return ""
    except Exception:
        return ""
    title = (getattr(ch_ent, "title", None) or "").strip()
    if title:
        parts.append(title)
    try:
        if hasattr(client, "__call__"):
            full_ch = await client(GetFullChannelRequest(ch_ent))
            about = (getattr(getattr(full_ch, "full_chat", None), "about", None) or "").strip()
            if about:
                parts.append(about)
    except FloodWaitError:
        about = ""
    except Exception:
        about = ""
    if max_posts > 0 and hasattr(client, "get_messages"):
        try:
            recent_msgs = await client.get_messages(ch_ent, limit=max_posts)
            for msg in recent_msgs or []:
                txt = (getattr(msg, "message", None) or "").strip()
                if txt:
                    parts.append(txt[:200])
        except FloodWaitError:
            recent_msgs = []
        except Exception:
            recent_msgs = []
    return " | ".join(parts)[:700]


def _enforce_rule5_no_direct_send(send: bool, allow_rule5_bypass: bool = False) -> None:
    if send and not allow_rule5_bypass:
        raise RuntimeError(
            "Rule 5 violation: direct --send outside CRM is blocked without explicit --i-ran-rule5-dry-run. "
            "Ingest leads into CRM via MCP and run outreach preview/dry-run first."
        )


def extract_user_last_seen(user: Any) -> dict[str, Any]:
    """Extract normalized Telegram online-status bucket and timestamp from a Telethon User."""
    status = getattr(user, "status", None) if user is not None else None
    if status is None:
        return {"last_seen_bucket": "unknown", "was_online_ts": None}
    cls_name = type(status).__name__
    if cls_name == "UserStatusOnline":
        return {"last_seen_bucket": "online", "was_online_ts": None}
    if cls_name == "UserStatusRecently":
        return {"last_seen_bucket": "recently", "was_online_ts": None}
    if cls_name == "UserStatusLastWeek":
        return {"last_seen_bucket": "last_week", "was_online_ts": None}
    if cls_name == "UserStatusOffline":
        raw_dt = getattr(status, "was_online", None)
        ts_val: float | None = None
        if isinstance(raw_dt, datetime):
            dt_utc = raw_dt if raw_dt.tzinfo is not None else raw_dt.replace(tzinfo=timezone.utc)
            ts_val = float(dt_utc.timestamp())
        elif isinstance(raw_dt, (int, float)):
            ts_val = float(raw_dt)
        return {"last_seen_bucket": "offline", "was_online_ts": ts_val}
    if cls_name == "UserStatusLastMonth":
        return {"last_seen_bucket": "last_month", "was_online_ts": None}
    if cls_name == "UserStatusEmpty":
        return {"last_seen_bucket": "empty", "was_online_ts": None}
    return {"last_seen_bucket": "unknown", "was_online_ts": None}


def is_user_active_within_days(
    status_info: Mapping[str, Any] | None,
    max_days: int,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True if a user's Telegram status shows activity within ``max_days``."""
    if int(max_days or 0) <= 0:
        return True
    if not isinstance(status_info, Mapping):
        return False
    bucket = str(status_info.get("last_seen_bucket") or "unknown").strip().lower()
    if bucket in {"online", "recently"}:
        return True
    if bucket == "last_week":
        return int(max_days) >= 7
    if bucket == "last_month":
        return int(max_days) >= 30
    if bucket == "offline":
        raw_ts = status_info.get("was_online_ts")
        if raw_ts is None:
            return False
        try:
            was_ts = float(raw_ts)
        except (TypeError, ValueError):
            return False
        ref_now = float(time.time() if now_ts is None else now_ts)
        return (ref_now - was_ts) <= int(max_days) * 86400
    return False


async def scrape_group(client, group, msg_limit, delay, fh, exclude_paths,
                       mode="members", member_limit=100,
                       send=False, send_delay=45.0, max_send=0, send_state=None,
                       entity_cache=None, profile_cache=None, cursors=None,
                       allow_rule5_bypass=False, max_runtime_deadline=None,
                       days_back=None, session_key="", resolve_delay=0.0,
                       resolve_budget=None, max_last_seen_days=0,
                       ignore_cursor=False, backfill_chunk_msgs=0):
    _enforce_rule5_no_direct_send(bool(send), bool(allow_rule5_bypass))
    if entity_cache is None:
        entity_cache = {}
    if profile_cache is None:
        profile_cache = {}
    if cursors is None:
        cursors = {}
    cache_key = f"{session_key}::{group}" if session_key else group
    entity = await resolve_entity(
        client,
        group,
        entity_cache,
        session_key=session_key,
        resolve_delay=resolve_delay,
        resolve_budget=resolve_budget,
    )
    if entity is None:
        return []

    # Shared state for the sender loop below.  In posters mode these are
    # filled from scraped messages; in members mode they stay empty, but the
    # profile-failure paths still touch them, so they must exist either way.
    message_ids_by_sender = {}
    sample_by_sender = {}
    failed_message_ids = set()

    participants = []
    messages = []
    messages_read_failed = False
    previous_cursor = int(cursors.get(group, 0) or 0)
    pending_cursor = previous_cursor

    # Participant enumeration is the primary source.  Some broadcast/super
    # groups hide members; callers can use --mode posters as a fallback, or
    # --mode hybrid for 7-day-cooldown bounded members + incremental posters.
    if mode == "members":
        try:
            async for user in client.iter_participants(entity, limit=member_limit):
                participants.append(user)
            if not participants:
                print(f"# {group}: Telegram returned no visible participants (not a member-enumerable group)", file=sys.stderr)
        except FloodWaitError as fw:
            print(f"# {group}: participant FloodWait {fw.seconds}s -> skip group", file=sys.stderr)
            return []
        except Exception as e:
            print(f"# {group}: participant list unavailable ({e}); trying message authors", file=sys.stderr)
            mode = "posters"
    elif mode == "hybrid":
        members_ts_key = f"{group}__members_ts"
        try:
            last_members_ts = float(cursors.get(members_ts_key) or 0)
        except (TypeError, ValueError):
            last_members_ts = 0.0
        if ignore_cursor or (time.time() - last_members_ts) >= HYBRID_MEMBERS_COOLDOWN_SEC:
            try:
                async for user in client.iter_participants(entity, limit=member_limit or 300):
                    participants.append(user)
                cursors[members_ts_key] = time.time()
                if not participants:
                    print(f"# {group}: hybrid returned no visible participants; continuing to posters", file=sys.stderr)
            except FloodWaitError as fw:
                print(f"# {group}: hybrid participant FloodWait {fw.seconds}s -> continuing to posters", file=sys.stderr)
            except Exception as e:
                print(f"# {group}: hybrid participant list unavailable ({e}); continuing to posters", file=sys.stderr)

    if mode in ("posters", "hybrid"):
        try:
            if previous_cursor and not ignore_cursor:
                messages = [m async for m in client.iter_messages(
                    entity,
                    min_id=previous_cursor,
                    limit=msg_limit,
                    reverse=True,
                )]
                print(
                    f"# {group}: reading only messages newer than {previous_cursor} "
                    "(oldest first)",
                    file=sys.stderr,
                )
            else:
                messages = await client.get_messages(entity, limit=msg_limit)
        except Exception as e:
            # Cached InputPeerChannel may be stale (access_hash rotated / kicked) —
            # drop it and retry once with a fresh username resolve.
            if cache_key in entity_cache:
                entity_cache.pop(cache_key, None)
                save_entity_cache(entity_cache)
                print(f"# {group}: cached entity failed ({e}); re-resolving", file=sys.stderr)
                entity = await resolve_entity(
                    client,
                    group,
                    entity_cache,
                    session_key=session_key,
                    resolve_delay=resolve_delay,
                    resolve_budget=resolve_budget,
                )
                if entity is None:
                    if mode == "hybrid" and participants:
                        messages = []
                        messages_read_failed = True
                    else:
                        return []
                else:
                    try:
                        if previous_cursor and not ignore_cursor:
                            messages = [m async for m in client.iter_messages(
                                entity,
                                min_id=previous_cursor,
                                limit=msg_limit,
                                reverse=True,
                            )]
                        else:
                            messages = await client.get_messages(entity, limit=msg_limit)
                    except Exception as e2:
                        print(f"# {group}: message read failed after re-resolve: {e2}", file=sys.stderr)
                        if mode == "hybrid" and participants:
                            messages = []
                            messages_read_failed = True
                        else:
                            return []
            else:
                print(f"# {group}: message read failed: {e}", file=sys.stderr)
                if mode == "hybrid" and participants:
                    messages = []
                    messages_read_failed = True
                else:
                    return []
        pending_cursor = max(
            [int(getattr(m, "id", 0) or 0) for m in messages] or
            [previous_cursor]
        )

        def _parse_msg_dt(raw_dt):
            if isinstance(raw_dt, datetime):
                return raw_dt if raw_dt.tzinfo is not None else raw_dt.replace(tzinfo=timezone.utc)
            if isinstance(raw_dt, (int, float)):
                return datetime.fromtimestamp(float(raw_dt), tz=timezone.utc)
            if isinstance(raw_dt, str) and raw_dt.strip():
                try:
                    parsed = datetime.fromisoformat(raw_dt.strip().replace("Z", "+00:00"))
                    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
                except ValueError as exc:
                    logger.debug("scrape_group: ignoring unparseable message date %r: %s", raw_dt, exc)
            return None

        backfill_msg_ids = set()
        if (
            int(backfill_chunk_msgs or 0) > 0
            and not ignore_cursor
            and not cursors.get(f"{group}__backfill_done")
            and (max_runtime_deadline is None or (max_runtime_deadline - time.monotonic()) >= 8.0)
        ):
            bf_key = f"{group}__backfill_max_id"
            bf_max_id = int(cursors.get(bf_key) or 0)
            if bf_max_id <= 0:
                bf_max_id = (
                    min(
                        (int(getattr(m, "id", 0) or 0) for m in messages if int(getattr(m, "id", 0) or 0) > 0),
                        default=0,
                    )
                    or previous_cursor
                )
            if bf_max_id > 1:
                try:
                    older_msgs = [
                        m
                        async for m in client.iter_messages(
                            entity,
                            max_id=bf_max_id,
                            limit=int(backfill_chunk_msgs),
                        )
                    ]
                except FloodWaitError as fw:
                    print(
                        f"# {group}: backfill FloodWait {fw.seconds}s -> skip chunk",
                        file=sys.stderr,
                    )
                    older_msgs = []
                except Exception as exc:
                    print(
                        f"# {group}: backfill read failed ({exc}); keeping forward msgs",
                        file=sys.stderr,
                    )
                    older_msgs = None

                if older_msgs is not None:
                    older_ids = [
                        int(getattr(m, "id", 0) or 0)
                        for m in older_msgs
                        if int(getattr(m, "id", 0) or 0) > 0
                    ]
                    min_older_id = min(older_ids, default=0)
                    bf_days = int(days_back) if days_back is not None and int(days_back) > 0 else 180
                    bf_cutoff_dt = datetime.now(timezone.utc) - timedelta(days=bf_days)
                    older_dts = [
                        dt
                        for dt in (_parse_msg_dt(getattr(m, "date", None)) for m in older_msgs)
                        if dt is not None
                    ]
                    reached_cutoff = bool(older_dts) and min(older_dts) < bf_cutoff_dt
                    if (
                        len(older_msgs) < int(backfill_chunk_msgs)
                        or min_older_id <= 1
                        or reached_cutoff
                    ):
                        cursors[f"{group}__backfill_done"] = True
                    if min_older_id > 0:
                        cursors[bf_key] = min_older_id
                    elif not cursors.get(bf_key):
                        cursors[bf_key] = bf_max_id

                    seen_mids = {
                        int(getattr(m, "id", 0) or 0)
                        for m in messages
                        if int(getattr(m, "id", 0) or 0) > 0
                    }
                    for om in older_msgs:
                        om_id = int(getattr(om, "id", 0) or 0)
                        if om_id > 0:
                            if om_id in seen_mids:
                                continue
                            seen_mids.add(om_id)
                            backfill_msg_ids.add(om_id)
                        messages.append(om)
                    print(
                        f"# {group}: backfill +{len(backfill_msg_ids)} older msgs (next max_id={cursors.get(bf_key)}, done={bool(cursors.get(f'{group}__backfill_done'))})",
                        file=sys.stderr,
                    )

        cutoff_dt = (
            datetime.now(timezone.utc) - timedelta(days=int(days_back))
            if days_back is not None and int(days_back) > 0
            else None
        )
        if cutoff_dt is not None:
            fresh_messages = []
            for message in messages:
                m_dt = _parse_msg_dt(getattr(message, "date", None))
                if m_dt is not None and m_dt < cutoff_dt:
                    continue
                fresh_messages.append(message)
            messages = fresh_messages

        # Keep the message IDs behind each *user* sender.  Channel/anonymous
        # posts are not person leads and can never be resolved with
        # GetFullUserRequest; treating them as retryable would pin the cursor
        # forever on one permanent non-user message.
        for message in messages:
            sid = getattr(message, "sender_id", None)
            mid = int(getattr(message, "id", 0) or 0)
            from_id = getattr(message, "from_id", None)
            is_non_user = bool(getattr(message, "post", False)) or (
                from_id is not None
                and from_id.__class__.__name__ in {"PeerChannel", "PeerChat"}
            )
            if sid is not None and mid and not is_non_user:
                message_ids_by_sender.setdefault(sid, []).append(mid)
                text = (getattr(message, "message", None) or "").strip()
                if text:
                    prev_id, _prev = sample_by_sender.get(sid, (0, ""))
                    if mid >= prev_id:
                        sample_by_sender[sid] = (mid, text[:280])

    # dedupe against previously scraped ids
    exclude = set()
    if exclude_paths:
        for path in exclude_paths:
            try:
                for line in open(path):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        exclude.add(json.loads(line).get("id"))
                    except (json.JSONDecodeError, AttributeError):
                        exclude.add(int(line))
            except FileNotFoundError:
                pass
    print(f"# {group}: excluding {len(exclude)} already-scraped ids", file=sys.stderr)

    if mode == "members":
        sender_ids = []
        seen = set()
        for u in participants:
            uid = getattr(u, "id", None)
            if uid is None or uid in seen or uid in exclude:
                continue
            seen.add(uid)
            sender_ids.append(uid)
        user_by_id = {u.id: u for u in participants if getattr(u, "id", None) is not None}
        print(f"# {group}: {len(sender_ids)} participants", file=sys.stderr)
    elif mode == "hybrid":
        sender_ids = []
        seen = set()
        user_by_id = {}
        for u in participants:
            uid = getattr(u, "id", None)
            if uid is None:
                continue
            user_by_id[uid] = u
            if uid not in seen and uid not in exclude:
                seen.add(uid)
                sender_ids.append(uid)
        for m in messages:
            sid = getattr(m, "sender_id", None)
            if sid is None:
                continue
            if sid not in user_by_id and getattr(m, "sender", None) is not None:
                user_by_id[sid] = getattr(m, "sender", None)
            if sid not in seen and sid not in exclude:
                seen.add(sid)
                sender_ids.append(sid)
        print(
            f"# {group}: hybrid {len(participants)} participants + {len(messages)} msgs -> {len(sender_ids)} unique users",
            file=sys.stderr,
        )
    else:
        # unique sender ids, preserving order (most recent first), skip channel/anon posts
        sender_ids = []
        seen = set()
        for m in messages:
            sid = m.sender_id
            if sid is None or sid in seen or sid in exclude:
                continue
            seen.add(sid)
            sender_ids.append(sid)
        user_by_id = {getattr(m, "sender_id", None): getattr(m, "sender", None)
                      for m in messages if getattr(m, "sender_id", None) is not None}
        print(f"# {group}: {len(messages)} msgs -> {len(sender_ids)} unique senders", file=sys.stderr)

    rows = []
    cur_delay = delay
    for idx, sid in enumerate(sender_ids):
        if max_runtime_deadline is not None and time.monotonic() >= max_runtime_deadline:
            for rem_sid in sender_ids[idx:]:
                failed_message_ids.update(message_ids_by_sender.get(rem_sid, []))
            print(
                f"# {group}: runtime deadline reached after {idx}/{len(sender_ids)} senders",
                file=sys.stderr,
            )
            break
        user = user_by_id.get(sid)
        live_status = extract_user_last_seen(user)
        if max_last_seen_days > 0 and live_status["last_seen_bucket"] != "unknown":
            if not is_user_active_within_days(live_status, max_last_seen_days):
                continue
        cache_key = str(sid)
        cached = profile_cache.get(cache_key)
        cache_ttl = max(60, int(os.environ.get("TG_PROFILE_CACHE_TTL", "604800")))
        profile = cached.get("profile") if isinstance(cached, dict) else None
        fresh = bool(profile and time.time() - float(cached.get("fetched_at", 0)) < cache_ttl)
        if fresh and max_last_seen_days > 0 and not profile.get("last_seen_bucket"):
            if live_status["last_seen_bucket"] != "unknown":
                profile["last_seen_bucket"] = live_status["last_seen_bucket"]
                profile["was_online_ts"] = live_status["was_online_ts"]
            else:
                fresh = False
        try:
            if not fresh:
                full = await client(GetFullUserRequest(sid))
                user = next((u for u in full.users if getattr(u, "id", None) == sid), user)
                if user is None:
                    failed_message_ids.update(message_ids_by_sender.get(sid, []))
                    continue
                raw_bio = getattr(full.full_user, "about", None) or ""
                personal_chat_id = (
                    getattr(full.full_user, "personal_channel_id", None)
                    or getattr(full.full_user, "personal_chat_id", None)
                )
                personal_channel_txt = ""
                if not raw_bio.strip() and personal_chat_id:
                    personal_channel_txt = await fetch_personal_channel_context(client, personal_chat_id)
                full_status = extract_user_last_seen(user)
                if full_status["last_seen_bucket"] == "unknown" and live_status["last_seen_bucket"] != "unknown":
                    full_status = live_status
                profile = {
                    "id": sid, "username": getattr(user, "username", None),
                    "first_name": getattr(user, "first_name", None),
                    "last_name": getattr(user, "last_name", None),
                    "bio": raw_bio,
                    "personal_channel": personal_channel_txt,
                    "bot": bool(getattr(user, "bot", False)),
                    "deleted": bool(getattr(user, "deleted", False)),
                    "verified": bool(getattr(user, "verified", False)),
                    "premium": bool(getattr(user, "premium", False)),
                    "last_seen_bucket": full_status["last_seen_bucket"],
                    "was_online_ts": full_status["was_online_ts"],
                }
                profile_cache[cache_key] = {"fetched_at": time.time(), "profile": profile}
        except FloodWaitError as fw:
            wait = min(fw.seconds, 120)
            if max_runtime_deadline is not None and (max_runtime_deadline - time.monotonic()) <= wait:
                for rem_sid in sender_ids[idx:]:
                    failed_message_ids.update(message_ids_by_sender.get(rem_sid, []))
                print(
                    f"# {group}: FloodWait {fw.seconds}s exceeds runtime budget; stopping early",
                    file=sys.stderr,
                )
                break
            failed_message_ids.update(message_ids_by_sender.get(sid, []))
            print(f"# {group}: FloodWait {fw.seconds}s -> sleep {wait}s", file=sys.stderr)
            await asyncio.sleep(wait)
            cur_delay = min(cur_delay * 1.5, 6.0)
            continue
        except Exception:
            failed_message_ids.update(message_ids_by_sender.get(sid, []))
            continue  # retry inaccessible/transient profile lookups next run

        if not profile:
            failed_message_ids.update(message_ids_by_sender.get(sid, []))
            continue
        if profile.get("bot") or profile.get("deleted"):
            continue
        eff_status = (
            live_status
            if live_status["last_seen_bucket"] != "unknown"
            else {
                "last_seen_bucket": profile.get("last_seen_bucket", "unknown"),
                "was_online_ts": profile.get("was_online_ts"),
            }
        )
        if max_last_seen_days > 0 and not is_user_active_within_days(eff_status, max_last_seen_days):
            continue
        bio = profile.get("bio", "")
        pc_text = str(profile.get("personal_channel") or "")
        effective_bio = "\n".join(p.strip() for p in [bio, pc_text] if p and p.strip())
        name = " ".join(p for p in [profile.get("first_name"), profile.get("last_name")] if p)
        username = profile.get("username")
        role = categorize(effective_bio)
        sample = ""
        if mode in ("posters", "hybrid"):
            sample = sample_by_sender.get(sid, (0, ""))[1]
        if is_spam_shill({"name": name, "username": username, "bio": effective_bio, "sample": sample}):
            continue
        hard_dropped, hard_drop_reason = is_hard_dropped_profile(bio, sample, pc_text)
        if hard_dropped:
            continue
        buyer_type = detect_buyer_type(effective_bio, sample)
        intent_priority = "high" if has_buyer_intent(sample) else "normal"
        icp_matched = is_match(
            bio,
            role,
            sample,
            personal_channel_text=pc_text,
            allow_marketing_agencies=True,
        )
        profile_signals = score_tg_profile_signals(
            first_name=str(profile.get("first_name") or ""),
            last_name=str(profile.get("last_name") or ""),
            bio=bio,
            premium=bool(profile.get("premium", False)),
        )
        tier = classify_tier(
            bio,
            role,
            sample,
            buyer_type=buyer_type,
            intent_priority=intent_priority,
            personal_channel_text=pc_text,
            profile_quality_score=int(profile_signals["profile_quality_score"]),
        )
        row = {
            "source": "tg_groups",
            "lead_source": "tg_groups",
            "group": group,
            "id": sid,
            **(
                {"telegram_user_id": int(sid)}
                if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0
                else {}
            ),
            "username": username,
            "name": name,
            "bio": bio,
            "personal_channel": pc_text,
            "sample": sample,
            "links": extract_links(effective_bio) or extract_links(sample),
            "role": role,
            "buyer_type": buyer_type,
            "tier": tier,
            "intent_priority": intent_priority,
            "hard_drop_reason": hard_drop_reason,
            "icp_match": icp_matched,
            "verified": profile.get("verified", False),
            "premium": profile.get("premium", False),
            "profile_green_flags": profile_signals["profile_green_flags"],
            "profile_quality_score": profile_signals["profile_quality_score"],
            "last_seen_bucket": eff_status.get("last_seen_bucket", "unknown"),
            "was_online_ts": eff_status.get("was_online_ts"),
        }
        rows.append(row)
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        fh.flush()

        # optional: send personalized first-touch to ICP matches with a username
        if (send and row["icp_match"] and row["username"] and user
                and send_state is not None and row["id"] not in send_state["sent"]
                and (max_send == 0 or send_state["count"] < max_send)):
            text = build_message(row)
            ok = await try_send(client, user, text, send_state)
            row["message_sent"] = ok
            row["message_text"] = text if ok else None
            # rewrite the line we just wrote with send status
            fh.write(json.dumps({"_update_sent": row["id"], "sent": ok}) + "\n")
            fh.flush()
            await asyncio.sleep(send_delay)

        if not fresh:
            await asyncio.sleep(cur_delay)
    # Advance the cursor only after the whole group completed.  If Telegram
    # FloodWait or a transient profile failure interrupts the group, the next
    # run retries those messages instead of silently skipping them.
    if mode in ("posters", "hybrid") and not messages_read_failed:
        failed_forward_ids = failed_message_ids - backfill_msg_ids
        if failed_forward_ids:
            safe_cursor = min(failed_forward_ids) - 1
            cursors[group] = max(previous_cursor, safe_cursor)
            print(
                f"# {group}: {len(failed_forward_ids)} message(s) retryable; "
                f"cursor held at {cursors[group]}",
                file=sys.stderr,
            )
        else:
            cursors[group] = max(previous_cursor, pending_cursor)
    return rows


def build_message(row):
    """Original first touch: category pain, or a Latin angle when it exists."""
    product = row.get("project") or row.get("name") or ""
    return first_touch_for(row.get("category") or "", product, row.get("their_angle") or "")


async def try_send(client, user, text, send_state):
    if not dm_allowed(user):
        return False
    try:
        await client.send_message(user, text)
        send_state["sent"].add(user.id)
        send_state["count"] += 1
        print(f"#   -> sent to @{getattr(user,'username',user.id)}", file=sys.stderr)
        return True
    except FloodWaitError as fw:
        wait = min(fw.seconds, 300)
        print(f"#   FloodWait on send {fw.seconds}s -> sleep {wait}s", file=sys.stderr)
        await asyncio.sleep(wait)
        return False
    except Exception as e:
        print(f"#   send failed to {getattr(user,'username',user.id)}: {e}", file=sys.stderr)
        return False


def compute_group_deadline(
    overall_deadline: float | None,
    *,
    remaining_groups: int,
    per_group_sec: float = 0.0,
    now_mono: float | None = None,
    min_slice_sec: float = 15.0,
) -> float | None:
    """Compute a fair per-group deadline so one mega-chat never starves later groups."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    if float(per_group_sec or 0.0) > 0.0:
        g_dl = now + float(per_group_sec)
        return min(overall_deadline, g_dl) if overall_deadline is not None else g_dl
    if overall_deadline is None:
        return None
    if int(remaining_groups or 0) <= 1:
        return overall_deadline
    rem_total = max(0.0, float(overall_deadline) - now)
    fair_slice = max(float(min_slice_sec), rem_total / float(remaining_groups))
    return min(float(overall_deadline), now + fair_slice)


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--session", required=True)
    p.add_argument("--groups", required=True)
    p.add_argument("--msg-limit", type=int, default=400)
    p.add_argument("--mode", choices=("members", "posters", "hybrid"), default="posters",
                   help="posters = message authors (default); members = participant list; hybrid = 7d-cooldown members + incremental posters")
    p.add_argument("--member-limit", type=int, default=100)
    p.add_argument("--delay", type=float, default=2.0)
    p.add_argument("--output", required=True)
    p.add_argument("--append", action="store_true", help="append to --output instead of replacing it")
    p.add_argument("--exclude", action="append", default=[],
                   help="jsonl files with previously scraped ids to skip")
    p.add_argument("--send", action="store_true", help="DM ICP matches (blocked unless --i-ran-rule5-dry-run)")
    p.add_argument("--i-ran-rule5-dry-run", action="store_true",
                   help="explicit operator attestation required for direct --send")
    p.add_argument("--send-delay", type=float, default=45.0)
    p.add_argument("--max-send", type=int, default=0, help="0 = no cap")
    p.add_argument("--sent-file", default="/tmp/tg_sent_ids.json",
                   help="tracks already-messaged user ids")
    p.add_argument("--max-runtime-sec", type=float,
                   default=float(os.getenv("TG_SCRAPE_BUDGET_SEC", "0")),
                   help="Soft wall-clock budget in seconds across all groups (0 = unlimited)")
    p.add_argument("--per-group-runtime-sec", type=float, default=0.0,
                   help="Soft wall-clock cap per group in seconds (0 = auto fair-share --max-runtime-sec across groups)")
    p.add_argument("--days-back", type=int, default=0,
                   help="Only keep messages within last N days (0 = unlimited)")
    p.add_argument("--max-new-resolves", type=int, default=0,
                   help="Max uncached username resolves per run (0 = unlimited)")
    p.add_argument("--resolve-delay", type=float, default=2.0,
                   help="Seconds to pause between uncached username resolves")
    p.add_argument("--max-last-seen-days", type=int, default=0,
                   help="Only keep users active within N days (0 = unlimited)")
    p.add_argument("--ignore-cursor", action="store_true",
                   help="Bypass saved message/member cursors for deep backfill")
    p.add_argument("--backfill-chunk-msgs", type=int, default=0,
                   help="Fetch up to N older historical messages per group behind backfill cursor (0 = disabled)")
    p.add_argument("--golden-groups", default="",
                   help="Comma-separated high-yield group handles receiving --golden-per-group-sec budget")
    p.add_argument("--golden-per-group-sec", type=float, default=0.0,
                   help="Optional per-group runtime cap (s) for groups listed in --golden-groups")
    args = p.parse_args()

    _enforce_rule5_no_direct_send(bool(args.send), bool(args.i_ran_rule5_dry_run))

    api_id = int(os.getenv("TG_API_ID", "0"))
    api_hash = os.getenv("TG_API_HASH", "")
    if not api_id or not api_hash:
        print("TG_API_ID / TG_API_HASH not set", file=sys.stderr)
        sys.exit(1)

    groups = [g.strip() for g in args.groups.split(",") if g.strip()]

    send_state = None
    if args.send:
        send_state = {"sent": set(), "count": 0}
        try:
            send_state["sent"] = set(json.load(open(args.sent_file)))
        except Exception:
            pass

    client = TelegramClient(args.session, api_id, api_hash)
    entity_cache = load_entity_cache()
    profile_cache = load_json_state(PROFILE_CACHE_PATH)
    cursors = load_json_state(CURSOR_PATH)
    session_key = os.path.splitext(os.path.basename(args.session))[0]
    resolve_budget = {"max": max(0, int(args.max_new_resolves)), "used": 0}
    deadline = (time.monotonic() + args.max_runtime_sec) if args.max_runtime_sec > 0 else None
    total = 0
    golden_set = {x.strip().lstrip("@").lower() for x in str(getattr(args, "golden_groups", "") or "").split(",") if x.strip()}
    try:
        await client.start()
        with open(args.output, "a" if args.append else "w") as fh:
            for idx, g in enumerate(groups):
                if deadline is not None and time.monotonic() >= deadline:
                    print("# runtime budget exhausted; stopping group scan early", file=sys.stderr)
                    break
                g_low = g.strip().lstrip("@").lower()
                eff_per_group_sec = float(getattr(args, "per_group_runtime_sec", 0.0) or 0.0)
                if g_low in golden_set and float(getattr(args, "golden_per_group_sec", 0.0) or 0.0) > 0.0:
                    eff_per_group_sec = float(args.golden_per_group_sec)
                group_deadline = compute_group_deadline(
                    deadline,
                    remaining_groups=len(groups) - idx,
                    per_group_sec=eff_per_group_sec,
                )
                print(f"# scraping {args.mode} in {g} ...", file=sys.stderr)
                rows = await scrape_group(client, g, args.msg_limit, args.delay, fh,
                                          args.exclude, send=args.send,
                                          send_delay=args.send_delay,
                                          max_send=args.max_send,
                                          send_state=send_state,
                                          entity_cache=entity_cache,
                                          profile_cache=profile_cache,
                                          cursors=cursors,
                                          mode=args.mode,
                                          member_limit=args.member_limit,
                                          allow_rule5_bypass=args.i_ran_rule5_dry_run,
                                          max_runtime_deadline=group_deadline,
                                          days_back=args.days_back or None,
                                          session_key=session_key,
                                          resolve_delay=args.resolve_delay,
                                          resolve_budget=resolve_budget,
                                          max_last_seen_days=args.max_last_seen_days,
                                          ignore_cursor=args.ignore_cursor,
                                          backfill_chunk_msgs=int(getattr(args, "backfill_chunk_msgs", 0) or 0))
                matched = sum(1 for r in rows if r["icp_match"])
                print(f"# {g}: {len(rows)} users, {matched} ICP-match", file=sys.stderr)
                total += len(rows)
                save_json_state(PROFILE_CACHE_PATH, profile_cache)
                save_json_state(CURSOR_PATH, cursors)
    finally:
        save_json_state(PROFILE_CACHE_PATH, profile_cache)
        save_json_state(CURSOR_PATH, cursors)
        await client.disconnect()
        if send_state is not None:
            json.dump(sorted(send_state["sent"]), open(args.sent_file, "w"))
            print(f"# sent this run: {send_state['count']}", file=sys.stderr)
    print(f"# TOTAL users: {total} -> {args.output}", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
