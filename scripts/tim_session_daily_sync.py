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
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable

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
from leadgen.outreach_copy import build_outreach_sequence
from leadgen.supply_side import (
    NON_BUYER_ROLES,
    _clean_domain_brand,
    is_invalid_product_name,
    pick_best_product_url,
)
from leadgen.tg_enrich_leads import is_spam_shill
from leadgen.tg_scrape_posters import (
    HYBRID_MEMBERS_COOLDOWN_SEC,
    _TRADER_COMMERCIAL_OVERRIDE_RE,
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
]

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
        "cluster_id": candidate["cluster_id"],
        "cluster_name": candidate["cluster_name"],
        "group": candidate["group"],
        "sample": candidate.get("sample") or "",
        "icp_match": bool(candidate.get("icp_match")),
    }
    if not any(item.get("group") == new_entry["group"] for item in seen_list):
        seen_list.append(new_entry)
    merged = dict(winner)
    merged["groups_seen"] = seen_list
    if not merged.get("sample") and loser.get("sample"):
        merged["sample"] = loser["sample"]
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
    username = str(rec.get("username") or "").strip().lstrip("@")
    if not username or username.lower().endswith("bot"):
        return None

    bio = str(rec.get("bio") or "").strip()
    pc_text = str(rec.get("personal_channel") or "").strip()
    effective_bio = "\n".join(p for p in (bio, pc_text) if p)
    sample = str(rec.get("sample") or "").strip()
    name = str(rec.get("name") or username).strip()

    links_raw = list(rec.get("links") or [])
    prod_links = extract_product_links(effective_bio) or extract_product_links(sample)
    website = pick_best_product_url(
        {"website": prod_links[0] if prod_links else (links_raw[0] if links_raw else "")}
    )

    lang = detect_lead_language(
        {
            "name": name,
            "first_name": rec.get("first_name") or "",
            "last_name": rec.get("last_name") or "",
            "bio": effective_bio,
            "sample": sample,
            "website": website,
            "links": prod_links or links_raw,
        }
    )
    is_ru = lang == "ru"
    eff_lang = "ru" if is_ru else "en"
    target_campaign = CAMPAIGN_WHALES_RU_TG if is_ru else CAMPAIGN_WHALES_EN_TG
    copy_profile = "whale_mass_ru" if is_ru else "whale_mass"

    brand = _clean_domain_brand(website, effective_bio)
    if not brand:
        brand = clean_product_name(name, website, effective_bio)
    company = None if is_invalid_product_name(brand) else brand

    category = _map_buyer_type_to_category(str(rec.get("buyer_type") or ""))
    their_angle = (effective_bio or sample)[:500].strip()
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
            "source": "tg_groups",
            "lead_source": "tg_groups",
            "segment": "whale",
            "language": eff_lang,
        },
        copy_profile=copy_profile,
        segment="whale",
        language=eff_lang,
        provider="telegram",
    )

    payload: dict[str, Any] = {
        "username": username,
        "telegram_user_id": int(rec["id"]),
        "name": name,
        "company": company,
        "website": website or None,
        "category": category,
        "their_angle": their_angle,
        "our_angle": seq.step1_text,
        "hook": seq.step2_text,
        "step1_text": seq.step1_text,
        "step2_text": seq.step2_text,
        "step3_text": seq.step3_text,
        "audience": seq.audience,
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
            for k in ("created_leads", "updated_leads", "enrolled_in_campaign", "skipped_duplicates"):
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
    args = _build_arg_parser().parse_args(argv)
    return asyncio.run(_run_live_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
