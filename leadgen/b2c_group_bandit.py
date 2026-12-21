#!/usr/bin/env python3
"""Self-learning B2C Telegram chat rotation bandit and snowball discovery helper.

Tracks per-chat conversion yield (`b2c_group_yield.json`), prioritizes proven golden
chats alongside round-robin exploration, cools down dead/noisy chats, and safely
promotes verified B2C chats (`dynamic_b2c_groups.json` + `discovered_graph_seeds.txt`).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any

try:
    from gemini_decision import (
        is_gemini_decision_configured as _is_d2_configured,
        score_b2c_chat_decision as _score_b2c_chat_decision,
    )
except ImportError:
    try:
        from leadgen.gemini_decision import (
            is_gemini_decision_configured as _is_d2_configured,
            score_b2c_chat_decision as _score_b2c_chat_decision,
        )
    except ImportError:
        _is_d2_configured = None  # type: ignore[assignment]
        _score_b2c_chat_decision = None  # type: ignore[assignment]

_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
_TME_MENTION_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z][A-Za-z0-9_]{4,31})\b",
    re.IGNORECASE,
)
_AT_MENTION_RE = re.compile(
    r"(?:^|[\s(,;|\[])@([A-Za-z][A-Za-z0-9_]{4,31})\b(?!\.)",
)

_ANTI_ICP_CHAT_RE = re.compile(
    r"(?:"
    r"ofm|onlyfans|casinos?|betting|gambling|igaming|vibevo|sellermp|"
    r"fulfill?ment|фулфилмент|agenc(?:y|ies)|агентств|smm|freelanc\w*|фриланс|"
    r"\bjobs?\b|vacanc\w*|ваканс|airdrop\w*|signals?|сигнал\w*|\bpump\b|1c_|bitrix|битрикс|"
    r"wb_manager|ozon_manager|менеджер\w*\s*(?:wb|вб|озон|ozon)"
    r")",
    re.IGNORECASE,
)

_B2C_CHAT_TOPIC_RE = re.compile(
    r"(?:"
    r"\bb2c\b|d2c|dtc|e-?com(?:merce)?|shopify|wildberries|\bwb\b|ozon|brand\w*|бренд|"
    r"founder\w*|faound\w*|фаундер\w*|стартап\w*|startup\w*|indie|mobile\s*app|ios|android|"
    r"app\s*store|app\w*|приложен\w*|ai\b|нейросет\w*|saas|fintech|финтех|wallet|кошелек|"
    r"edtech|fitness|wellness|health|beauty|skincare|supplement\w*|ugc|reels|tiktok|"
    r"growth|маркетинг|трафик|продуктов\w*|разработ\w*|mini\s*app|tma|prop\s*firm|propfirm"
    r")",
    re.IGNORECASE,
)

_RESERVED_HANDLES = frozenset(
    {
        "joinchat",
        "addstickers",
        "share",
        "proxy",
        "socks",
        "telegram",
        "support",
        "admin",
        "channel",
        "botfather",
        "grouphelp",
        "combot",
        "shieldy",
        "rose",
    }
)


def _norm_handle(raw: Any) -> str:
    tok = str(raw or "").strip().split("#", 1)[0].split("?", 1)[0].strip()
    if not tok:
        return ""
    tok = re.sub(
        r"^https?://(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?",
        "",
        tok,
        flags=re.IGNORECASE,
    )
    tok = tok.split("/", 1)[0].strip().lstrip("@")
    return tok


def _norm_key(raw: Any) -> str:
    return _norm_handle(raw).lower()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}


def load_group_yield_state(state_path: Path) -> dict[str, Any]:
    """Load persisted per-group yield stats from ``b2c_group_yield.json``."""
    raw = _load_json_dict(state_path)
    groups_raw = raw.get("groups")
    groups: dict[str, dict[str, Any]] = {}
    if isinstance(groups_raw, dict):
        for k, v in groups_raw.items():
            key = _norm_key(k)
            if not key or not isinstance(v, Mapping):
                continue
            groups[key] = {
                "runs": max(0, int(v.get("runs") or 0)),
                "raw_total": max(0, int(v.get("raw_total") or 0)),
                "qualified_total": max(0, int(v.get("qualified_total") or 0)),
                "approved_total": max(0, int(v.get("approved_total") or 0)),
                "zero_streak": max(0, int(v.get("zero_streak") or 0)),
                "cooldown_until": float(v.get("cooldown_until") or 0.0),
                "last_run_at": float(v.get("last_run_at") or 0.0),
            }
    return {"groups": groups}


def save_group_yield_state(state_path: Path, state: Mapping[str, Any]) -> None:
    """Atomically persist ``b2c_group_yield.json``."""
    groups_in = state.get("groups") if isinstance(state, Mapping) else None
    groups_out: dict[str, dict[str, Any]] = {}
    if isinstance(groups_in, Mapping):
        for k, v in groups_in.items():
            key = _norm_key(k)
            if not key or not isinstance(v, Mapping):
                continue
            groups_out[key] = {
                "runs": max(0, int(v.get("runs") or 0)),
                "raw_total": max(0, int(v.get("raw_total") or 0)),
                "qualified_total": max(0, int(v.get("qualified_total") or 0)),
                "approved_total": max(0, int(v.get("approved_total") or 0)),
                "zero_streak": max(0, int(v.get("zero_streak") or 0)),
                "cooldown_until": float(v.get("cooldown_until") or 0.0),
                "last_run_at": float(v.get("last_run_at") or 0.0),
            }
    _atomic_write_json(state_path, {"groups": groups_out})


def _norm_count_map(counts: Mapping[str, int] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    if not isinstance(counts, Mapping):
        return out
    for k, v in counts.items():
        key = _norm_key(k)
        if not key:
            continue
        try:
            out[key] = out.get(key, 0) + max(0, int(v or 0))
        except (TypeError, ValueError):
            continue
    return out


def record_group_run_outcomes(
    state_path: Path,
    *,
    scanned_groups: Iterable[str],
    raw_by_group: Mapping[str, int],
    qualified_by_group: Mapping[str, int],
    approved_by_group: Mapping[str, int],
    now_ts: float | None = None,
    zero_streak_cooldown_threshold: int = 4,
    cooldown_days: float = 14.0,
) -> dict[str, Any]:
    """Update per-group yield counters, reset productive chats, and cool down dry ones."""
    ts = time.time() if now_ts is None else float(now_ts)
    state = load_group_yield_state(state_path)
    groups_map: dict[str, dict[str, Any]] = state["groups"]

    raw_map = _norm_count_map(raw_by_group)
    qual_map = _norm_count_map(qualified_by_group)
    app_map = _norm_count_map(approved_by_group)

    ordered_keys: list[str] = []
    seen_keys: set[str] = set()
    for raw_g in scanned_groups or ():
        key = _norm_key(raw_g)
        if key and key not in seen_keys:
            seen_keys.add(key)
            ordered_keys.append(key)
    for extra_map in (raw_map, qual_map, app_map):
        for key in extra_map:
            if key and key not in seen_keys:
                seen_keys.add(key)
                ordered_keys.append(key)

    cd_threshold = max(1, int(zero_streak_cooldown_threshold))
    cd_sec = max(0.0, float(cooldown_days)) * 86400.0

    for key in ordered_keys:
        entry = groups_map.setdefault(
            key,
            {
                "runs": 0,
                "raw_total": 0,
                "qualified_total": 0,
                "approved_total": 0,
                "zero_streak": 0,
                "cooldown_until": 0.0,
                "last_run_at": 0.0,
            },
        )
        raw_inc = raw_map.get(key, 0)
        qual_inc = qual_map.get(key, 0)
        app_inc = app_map.get(key, 0)

        entry["runs"] = int(entry.get("runs") or 0) + 1
        entry["raw_total"] = int(entry.get("raw_total") or 0) + raw_inc
        entry["qualified_total"] = int(entry.get("qualified_total") or 0) + qual_inc
        entry["approved_total"] = int(entry.get("approved_total") or 0) + app_inc
        entry["last_run_at"] = ts

        if qual_inc > 0 or app_inc > 0:
            entry["zero_streak"] = 0
            entry["cooldown_until"] = 0.0
        else:
            streak = int(entry.get("zero_streak") or 0) + 1
            entry["zero_streak"] = streak
            if streak >= cd_threshold and cd_sec > 0.0:
                entry["cooldown_until"] = ts + cd_sec

    save_group_yield_state(state_path, state)
    return state


def _default_rotate_window(groups: Sequence[str], cursor_path: Path, window_size: int) -> list[str]:
    items = list(groups)
    if not items:
        return []
    win = max(1, int(window_size))
    if len(items) <= win:
        return items
    cur_data = _load_json_dict(cursor_path)
    try:
        offset = max(0, int(cur_data.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    start = offset % len(items)
    picked = [items[(start + i) % len(items)] for i in range(win)]
    next_offset = (start + win) % len(items)
    _atomic_write_json(cursor_path, {"offset": next_offset, "total": len(items)})
    return picked


def select_prioritized_groups_window(
    groups: Sequence[str],
    *,
    state_path: Path,
    cursor_path: Path,
    window_size: int = 15,
    golden_slots: int = 5,
    rotate_fn: Callable[[Sequence[str], Path, int], list[str]] | None = None,
    now_ts: float | None = None,
) -> tuple[list[str], list[str]]:
    """Select active chats: top-yielding golden slots + rotated exploration window."""
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in groups or ():
        clean = _norm_handle(raw)
        key = clean.lower()
        if not clean or key in seen:
            continue
        seen.add(key)
        deduped.append(clean)

    if not deduped:
        return [], []

    ts = time.time() if now_ts is None else float(now_ts)
    state = load_group_yield_state(state_path)
    groups_map = state.get("groups") or {}

    eligible = [
        g
        for g in deduped
        if float((groups_map.get(g.lower()) or {}).get("cooldown_until") or 0.0) <= ts
    ]
    if not eligible:
        eligible = list(deduped)

    eff_window = max(1, int(window_size))
    golden_candidates: list[tuple[tuple[float, float], str]] = []
    explore: list[str] = []
    for g in eligible:
        st = groups_map.get(g.lower()) or {}
        app_tot = int(st.get("approved_total") or 0)
        qual_tot = int(st.get("qualified_total") or 0)
        if app_tot > 0 or qual_tot > 0:
            runs = max(1, int(st.get("runs") or 1))
            score = float(app_tot * 2 + qual_tot) / float(runs)
            last_run = float(st.get("last_run_at") or 0.0)
            golden_candidates.append(((score, -last_run), g))
        else:
            explore.append(g)

    golden_candidates.sort(key=lambda item: item[0], reverse=True)
    max_golden = min(max(0, int(golden_slots)), eff_window, len(golden_candidates))
    golden_picked = [item[1] for item in golden_candidates[:max_golden]]

    # Any golden chats beyond golden_slots stay eligible for round-robin rotation.
    if len(golden_candidates) > max_golden:
        explore.extend(item[1] for item in golden_candidates[max_golden:])

    rem_slots = max(0, eff_window - len(golden_picked))
    explore_picked: list[str] = []
    if rem_slots > 0 and explore:
        if rotate_fn is not None:
            try:
                explore_picked = list(rotate_fn(explore, cursor_path, window_size=rem_slots))  # type: ignore[call-arg]
            except TypeError:
                explore_picked = list(rotate_fn(explore, cursor_path, rem_slots))
        else:
            explore_picked = _default_rotate_window(explore, cursor_path, rem_slots)

    return golden_picked + explore_picked, golden_picked


def is_b2c_promotable_chat(
    handle: str,
    title: str = "",
    about: str = "",
    participants_count: int = 0,
) -> bool:
    """Return True if a TG chat handle/metadata looks safe and B2C-relevant to scan."""
    clean = _norm_handle(handle)
    low = clean.lower()
    if not clean or not _HANDLE_RE.fullmatch(clean):
        return False
    if low.endswith("bot") or low in _RESERVED_HANDLES:
        return False

    blob = " ".join(part for part in (clean, str(title or "").strip(), str(about or "").strip()) if part)
    if _ANTI_ICP_CHAT_RE.search(blob):
        return False

    try:
        pcount = int(participants_count or 0)
    except (TypeError, ValueError):
        pcount = 0
    if pcount > 0 and (pcount < 200 or pcount > 250000):
        return False

    meta_blob = " ".join(part for part in (str(title or "").strip(), str(about or "").strip()) if part)
    if meta_blob and not _B2C_CHAT_TOPIC_RE.search(meta_blob):
        return False

    return True


def extract_b2c_chat_mentions_from_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    existing_groups: Iterable[str] = (),
) -> list[str]:
    """Extract promotable TG chat/channel handles mentioned by qualified B2C founders."""
    existing_low = {_norm_key(g) for g in existing_groups or () if _norm_key(g)}
    found: list[str] = []
    seen_low = set(existing_low)

    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        own_low = _norm_key(row.get("username") or row.get("telegram_username") or "")
        text_parts: list[str] = []
        for field in ("bio", "personal_channel", "sample"):
            val = str(row.get(field) or "").strip()
            if val:
                text_parts.append(val)
        for link in row.get("links") or ():
            if isinstance(link, str) and link.strip():
                text_parts.append(link.strip())
        if not text_parts:
            continue
        blob = "\n".join(text_parts)

        candidates: list[str] = []
        for m in _TME_MENTION_RE.finditer(blob):
            candidates.append(m.group(1))
        for m in _AT_MENTION_RE.finditer(blob):
            candidates.append(m.group(1))

        for cand in candidates:
            clean = _norm_handle(cand)
            low = clean.lower()
            if not clean or low == own_low or low in seen_low:
                continue
            if not is_b2c_promotable_chat(clean):
                continue
            seen_low.add(low)
            found.append(clean)

    return found


def load_dynamic_b2c_groups(state_dir: Path, *, max_groups: int = 120) -> list[str]:
    """Load auto-promoted B2C chat handles from ``dynamic_b2c_groups.json``."""
    data = _load_json_dict(Path(state_dir) / "dynamic_b2c_groups.json")
    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    cap = max(0, int(max_groups))
    for item in raw_groups:
        raw_h = item.get("username") if isinstance(item, Mapping) else item
        clean = _norm_handle(raw_h)
        low = clean.lower()
        if not clean or low in seen or not is_b2c_promotable_chat(clean):
            continue
        seen.add(low)
        out.append(clean)
        if cap > 0 and len(out) >= cap:
            break
    return out


def promote_discovered_b2c_chats(
    state_dir: Path,
    *,
    candidates: Iterable[Mapping[str, Any] | str],
    existing_groups: Iterable[str] = (),
    max_new_per_day: int = 5,
    max_total: int = 120,
    now_ts: float | None = None,
) -> list[str]:
    """Promote validated B2C chats into dynamic rotation & channel-graph seeds (capped daily)."""
    st_dir = Path(state_dir)
    dyn_path = st_dir / "dynamic_b2c_groups.json"
    ts = time.time() if now_ts is None else float(now_ts)
    today_utc = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")

    data = _load_json_dict(dyn_path)
    stored_groups: list[dict[str, Any]] = []
    seen_low: set[str] = {_norm_key(g) for g in existing_groups or () if _norm_key(g)}
    for item in data.get("groups") or []:
        if isinstance(item, Mapping):
            clean = _norm_handle(item.get("username") or item.get("handle"))
            meta = dict(item)
        else:
            clean = _norm_handle(item)
            meta = {"username": clean}
        low = clean.lower()
        if not clean or any(_norm_key(x.get("username")) == low for x in stored_groups):
            continue
        meta["username"] = clean
        stored_groups.append(meta)
        seen_low.add(low)

    daily_promotions = data.get("daily_promotions") if isinstance(data.get("daily_promotions"), dict) else {}
    promoted_today = max(0, int(daily_promotions.get(today_utc) or 0))
    daily_cap = max(0, int(max_new_per_day))
    total_cap = max(0, int(max_total))

    newly_promoted: list[str] = []
    for cand in candidates or ():
        if daily_cap > 0 and promoted_today >= daily_cap:
            break
        if total_cap > 0 and len(stored_groups) >= total_cap:
            break
        if isinstance(cand, Mapping):
            clean = _norm_handle(cand.get("username") or cand.get("handle") or cand.get("channel"))
            title = str(cand.get("title") or "").strip()
            about = str(cand.get("about") or cand.get("bio") or "").strip()
            pcount = int(cand.get("participants_count") or cand.get("subscribers") or 0)
            discovered_via = str(cand.get("discovered_via") or cand.get("source") or "snowball").strip()
        else:
            clean = _norm_handle(cand)
            title = ""
            about = ""
            pcount = 0
            discovered_via = "snowball"
        low = clean.lower()
        if not clean or low in seen_low:
            continue
        if not is_b2c_promotable_chat(clean, title=title, about=about, participants_count=pcount):
            continue
        if (
            (title or about)
            and _is_d2_configured is not None
            and _score_b2c_chat_decision is not None
            and _is_d2_configured()
            and os.getenv("GEMINI_DECISION_CHAT_FILTER", "1") != "0"
        ):
            chat_verdict = _score_b2c_chat_decision(clean, title, about, pcount)
            if chat_verdict.get("ok") and not chat_verdict.get("pass_chat"):
                continue
        seen_low.add(low)
        stored_groups.append(
            {
                "username": clean,
                "title": title,
                "about": about[:240],
                "participants_count": pcount,
                "discovered_via": discovered_via,
                "promoted_at": today_utc,
            }
        )
        newly_promoted.append(clean)
        promoted_today += 1

    if newly_promoted:
        daily_promotions[today_utc] = promoted_today
        # Keep only recent 14 days of daily counters.
        recent_days = sorted(daily_promotions.keys())[-14:]
        trimmed_daily = {d: int(daily_promotions[d] or 0) for d in recent_days}
        _atomic_write_json(
            dyn_path,
            {
                "groups": stored_groups[:total_cap] if total_cap > 0 else stored_groups,
                "daily_promotions": trimmed_daily,
            },
        )

        seeds_path = st_dir / "discovered_graph_seeds.txt"
        existing_seeds: list[str] = []
        existing_seed_keys: set[str] = set()
        if seeds_path.is_file():
            for line in seeds_path.read_text(encoding="utf-8", errors="replace").splitlines():
                sc = _norm_handle(line)
                sk = sc.lower()
                if sc and sk not in existing_seed_keys:
                    existing_seed_keys.add(sk)
                    existing_seeds.append(sc)
        added_seeds = False
        for handle in newly_promoted:
            hk = handle.lower()
            if hk not in existing_seed_keys:
                existing_seed_keys.add(hk)
                existing_seeds.append(handle)
                added_seeds = True
        if added_seeds or not seeds_path.is_file():
            st_dir.mkdir(parents=True, exist_ok=True)
            tmp_seeds = seeds_path.with_name(f".{seeds_path.name}.tmp.{os.getpid()}")
            tmp_seeds.write_text("\n".join(existing_seeds) + "\n", encoding="utf-8")
            tmp_seeds.replace(seeds_path)

    return newly_promoted
