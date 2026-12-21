#!/usr/bin/env python3
"""Isolated Telegram reverse-phone probe (`data/scraper_sessions/phone_checker_*.session` ONLY).

Resolves personal mobile E.164 phone numbers of verified decision-makers into live
Telegram `@username` / `tg_id` / `is_premium` hits via `ImportContactsRequest` +
immediate `DeleteContactsRequest` cleanup, backed by a 14-day atomic JSON cache.

Security & Anti-Ban Invariants:
- Strictly refuses ANY session path outside `scraper_sessions/` or not matching
  `phone_checker_*.session` (never touches outreach `data/sessions/`).
- Gracefully returns `{}` when Telethon or an isolated checker session is missing
  (zero fake data, zero stubbed hits).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import random
import re
import tempfile
import threading
import time
from typing import Any
import unicodedata

logger = logging.getLogger(__name__)

CACHE_TTL_SEC = 14 * 86400
CACHE_SCHEMA_VERSION = 2
DEFAULT_MAX_BATCH = 10
_CACHE_LOCK = threading.RLock()
_PHONE_CHECKER_NAME_RE = re.compile(r"^phone_checker_[A-Za-z0-9_-]+\.session$", re.I)


def _default_state_dir() -> Path:
    raw = (os.environ.get("LEADGEN_STATE_DIR") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent.parent / "data" / "leadgen_state"


def _default_cache_path() -> Path:
    return _default_state_dir() / "tg_phone_probe_cache.json"


def _default_checker_session() -> Path | None:
    env_path = (os.environ.get("TG_PHONE_CHECKER_SESSION") or "").strip()
    if env_path:
        return Path(env_path)
    base = Path(__file__).resolve().parent.parent / "data" / "scraper_sessions"
    if not base.is_dir():
        return None
    cands = sorted(
        p for p in base.iterdir()
        if p.is_file() and _PHONE_CHECKER_NAME_RE.match(p.name)
    )
    return cands[0] if cands else None


def validate_isolated_checker_session(session_path: str | Path) -> Path:
    """Allow ONLY `scraper_sessions/phone_checker_*.session`; reject all outreach sessions."""
    raw = str(session_path or "").strip()
    if not raw:
        raise ValueError("Empty Telegram phone-checker session path")
    p = Path(raw).expanduser()
    resolved = p.resolve()
    parts_low = [part.lower() for part in resolved.parts]
    if "sessions" in parts_low and "scraper_sessions" not in parts_low:
        raise ValueError(f"Refusing outreach session path for phone probe: {resolved}")
    if "scraper_sessions" not in parts_low:
        raise ValueError(f"Phone probe requires session inside scraper_sessions/: {resolved}")
    if not _PHONE_CHECKER_NAME_RE.match(resolved.name):
        raise ValueError(f"Phone probe session filename must match phone_checker_*.session: {resolved.name}")
    return resolved


def _normalize_phone_e164(raw: str) -> str:
    txt = str(raw or "").strip()
    digits = re.sub(r"\D", "", txt)
    if not (7 <= len(digits) <= 15):
        return ""
    return f"+{digits}"


def _read_cache(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                str(k): dict(v)
                for k, v in data.items()
                if isinstance(v, dict)
            }
    except (OSError, ValueError):
        return {}
    return {}


def _write_cache_atomic(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tg_phone_probe_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entries, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _run_coro_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Fallback when called from an active event loop.
    box: list[Any] = []
    err_box: list[BaseException] = []

    def _runner() -> None:
        try:
            box.append(asyncio.run(coro))
        except BaseException as exc:
            err_box.append(exc)

    th = threading.Thread(target=_runner, daemon=True)
    th.start()
    th.join(timeout=60)
    if err_box:
        raise err_box[0]
    return box[0] if box else {}


def _classify_tg_user_status(status_obj: Any, now_epoch: float) -> tuple[str, bool]:
    """Return `(last_seen_bucket, is_active_14d)` from a Telethon `UserStatus*` object."""
    if status_obj is None:
        return "long_time_ago", False
    cls_name = type(status_obj).__name__
    if cls_name == "UserStatusOnline":
        return "online", True
    if cls_name == "UserStatusRecently":
        return "recently", True
    if cls_name == "UserStatusLastWeek":
        return "last_week", True
    if cls_name == "UserStatusLastMonth":
        return "last_month", False
    if cls_name == "UserStatusOffline":
        was_online = getattr(status_obj, "was_online", None)
        ts: float | None = None
        if isinstance(was_online, datetime):
            dt = was_online if was_online.tzinfo is not None else was_online.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
        elif isinstance(was_online, (int, float)) and not isinstance(was_online, bool):
            ts = float(was_online)
        if ts is not None:
            age_sec = max(0.0, now_epoch - ts)
            days = int(age_sec // 86400)
            return f"offline_{days}d", age_sec <= 14 * 86400
        return "long_time_ago", False
    return "long_time_ago", False


def _norm_ascii_tokens(text: str) -> list[str]:
    norm = unicodedata.normalize("NFKD", str(text or ""))
    ascii_txt = norm.encode("ascii", "ignore").decode("ascii").lower()
    return [t for t in re.split(r"[^a-z0-9]+", ascii_txt) if t]


def _token_matches(dm_tok: str, tg_tok: str) -> bool:
    if not dm_tok or not tg_tok:
        return False
    if dm_tok == tg_tok:
        return True
    if len(dm_tok) >= 4 and len(tg_tok) >= 4 and (tg_tok.startswith(dm_tok[:4]) or dm_tok.startswith(tg_tok[:4])):
        return True
    return False


def evaluate_tg_probe_match(
    probe_res: Mapping[str, Any],
    dm_name: str,
    *,
    phone_owner_verified: bool = False,
) -> dict[str, Any]:
    """Gate Telegram phone-probe hits on live recency (`<=14d`) AND owner name match.

    When `phone_owner_verified=True` (e.g., TrestleIQ `name_match=True` already verified
    the phone's real owner) and Telegram hides the real name (empty or legacy `Check <n>`
    import alias with no public username), treat owner identity as confirmed so active
    `<=14d` founders are not falsely dropped.
    """
    enriched = dict(probe_res)
    found = bool(enriched.get("found"))
    if not found:
        enriched.update(
            {
                "tg_name_match": False,
                "is_active_14d": False,
                "tg_usable": False,
                "tg_reject_reason": "not_on_telegram",
            }
        )
        return enriched

    is_active_14d = bool(enriched.get("is_active_14d"))
    dm_tokens = [t for t in _norm_ascii_tokens(dm_name) if len(t) >= 2]
    first_tok = dm_tokens[0] if dm_tokens else ""
    last_tok = dm_tokens[-1] if len(dm_tokens) >= 2 and len(dm_tokens[-1]) >= 3 else ""

    raw_tg_first = str(enriched.get("tg_first_name") or "").strip()
    raw_tg_last = str(enriched.get("tg_last_name") or "").strip()
    is_legacy_probe_alias = raw_tg_first == "Check" and raw_tg_last.isdigit()
    if is_legacy_probe_alias:
        tg_name_tokens: list[str] = []
    else:
        tg_name_tokens = _norm_ascii_tokens(f"{raw_tg_first} {raw_tg_last}")

    tg_uname_raw = str(enriched.get("tg_username") or "").strip().lstrip("@").lower()
    tg_uname_alnum = re.sub(r"[^a-z0-9]+", "", tg_uname_raw)

    name_match = False
    if first_tok or last_tok:
        for ttok in tg_name_tokens:
            if (first_tok and _token_matches(first_tok, ttok)) or (last_tok and _token_matches(last_tok, ttok)):
                name_match = True
                break
        if not name_match and tg_uname_alnum:
            if (len(last_tok) >= 4 and last_tok in tg_uname_alnum) or (
                len(first_tok) >= 4 and first_tok in tg_uname_alnum
            ):
                name_match = True

    if phone_owner_verified and not name_match and not tg_name_tokens and not tg_uname_alnum:
        name_match = True

    tg_usable = bool(found and is_active_14d and name_match)
    if tg_usable:
        reject_reason = ""
    elif not name_match:
        reject_reason = "owner_name_mismatch"
    else:
        reject_reason = "stale_last_seen"

    enriched.update(
        {
            "tg_name_match": name_match,
            "is_active_14d": is_active_14d,
            "tg_usable": tg_usable,
            "tg_reject_reason": reject_reason,
        }
    )
    return enriched


async def _telethon_import_and_cleanup(
    session_path: Path,
    phones: list[str],
    *,
    api_id: int,
    api_hash: str,
) -> dict[str, dict[str, Any]]:
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.contacts import DeleteContactsRequest, ImportContactsRequest
    from telethon.tl.types import InputPhoneContact

    results: dict[str, dict[str, Any]] = {}
    client = TelegramClient(str(session_path), api_id, api_hash, flood_sleep_threshold=60)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            logger.warning("Isolated phone checker session not authorized: %s", session_path.name)
            return {}
        now_epoch = time.time()
        for idx, phone in enumerate(phones):
            cid = int(time.time() * 1000) % 1_000_000_000 + idx
            contact = InputPhoneContact(client_id=cid, phone=phone, first_name="Check", last_name=str(idx))
            try:
                imported = await client(ImportContactsRequest([contact]))
            except FloodWaitError as exc:
                logger.warning("TG phone probe FloodWait (%ss); stopping batch", getattr(exc, "seconds", 0))
                break
            users = list(getattr(imported, "users", None) or [])
            if users:
                u = users[0]
                uname = str(getattr(u, "username", "") or "").strip().lstrip("@")
                tg_first = str(getattr(u, "first_name", "") or "").strip()
                tg_last = str(getattr(u, "last_name", "") or "").strip()
                bucket, active_14d = _classify_tg_user_status(getattr(u, "status", None), now_epoch)
                try:
                    del_res = await client(DeleteContactsRequest(id=[u]))
                    del_users = list(getattr(del_res, "users", None) or [])
                    if del_users:
                        du = del_users[0]
                        du_first = str(getattr(du, "first_name", "") or "").strip()
                        du_last = str(getattr(du, "last_name", "") or "").strip()
                        if du_first or du_last:
                            tg_first, tg_last = du_first, du_last
                except Exception as del_exc:
                    logger.debug("Cleanup DeleteContactsRequest failed for %s: %s", phone, del_exc)
                if tg_first == "Check" and tg_last.isdigit():
                    tg_first, tg_last = "", ""
                results[phone] = {
                    "found": True,
                    "tg_username": uname,
                    "tg_id": int(getattr(u, "id", 0)) or None,
                    "tg_first_name": tg_first,
                    "tg_last_name": tg_last,
                    "tg_last_seen_bucket": bucket,
                    "is_active_14d": active_14d,
                    "is_premium": bool(getattr(u, "premium", False)),
                    "status": "found_with_username" if uname else "found_no_username",
                    "cache_schema_v": CACHE_SCHEMA_VERSION,
                }
            else:
                results[phone] = {
                    "found": False,
                    "tg_username": "",
                    "tg_id": None,
                    "tg_first_name": "",
                    "tg_last_name": "",
                    "tg_last_seen_bucket": "",
                    "is_active_14d": False,
                    "is_premium": False,
                    "status": "not_on_telegram",
                    "cache_schema_v": CACHE_SCHEMA_VERSION,
                }
            if idx + 1 < len(phones):
                await asyncio.sleep(random.uniform(1.5, 3.0))
    finally:
        await client.disconnect()
    return results


def probe_phones_in_telegram(
    phones: Sequence[str],
    *,
    session_path: str | Path | None = None,
    cache_path: str | Path | None = None,
    client_fn: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None,
    max_batch: int = DEFAULT_MAX_BATCH,
    now_ts: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Reverse-probe E.164 mobile numbers in Telegram via isolated `phone_checker_*.session`.

    - Always validates session isolation (raises `ValueError` for `data/sessions/*`).
    - Reads/writes 14-day atomic JSON cache to avoid repeat ImportContacts calls.
    - Never fakes hits when Telethon or credentials/session are unavailable.
    """
    validated_session: Path | None = None
    if session_path is not None:
        validated_session = validate_isolated_checker_session(session_path)
    elif client_fn is None:
        auto_sess = _default_checker_session()
        if auto_sess is None:
            return {}
        validated_session = validate_isolated_checker_session(auto_sess)

    clean_phones: list[str] = []
    seen_p: set[str] = set()
    for raw in phones or ():
        norm = _normalize_phone_e164(raw)
        if norm and norm not in seen_p:
            seen_p.add(norm)
            clean_phones.append(norm)
    if not clean_phones:
        return {}

    now_epoch = time.time() if now_ts is None else float(now_ts)
    resolved_cache = Path(cache_path) if cache_path is not None else _default_cache_path()
    output: dict[str, dict[str, Any]] = {}
    to_query: list[str] = []

    with _CACHE_LOCK:
        cache_data = _read_cache(resolved_cache)
        for ph in clean_phones:
            entry = cache_data.get(ph)
            if isinstance(entry, dict):
                try:
                    cached_at = float(entry.get("cached_at") or 0.0)
                    schema_v = int(entry.get("cache_schema_v") or 0)
                except (TypeError, ValueError):
                    cached_at = 0.0
                    schema_v = 0
                if schema_v >= CACHE_SCHEMA_VERSION and (now_epoch - cached_at < CACHE_TTL_SEC):
                    output[ph] = {
                        "found": bool(entry.get("found")),
                        "tg_username": str(entry.get("tg_username") or ""),
                        "tg_id": entry.get("tg_id"),
                        "tg_first_name": str(entry.get("tg_first_name") or ""),
                        "tg_last_name": str(entry.get("tg_last_name") or ""),
                        "tg_last_seen_bucket": str(entry.get("tg_last_seen_bucket") or ""),
                        "is_active_14d": bool(entry.get("is_active_14d")),
                        "is_premium": bool(entry.get("is_premium")),
                        "status": str(entry.get("status") or "cached"),
                        "cache_schema_v": schema_v,
                        "cached": True,
                    }
                    continue
            to_query.append(ph)

    batch = to_query[: max(0, int(max_batch))]
    if not batch:
        return output

    fresh: dict[str, dict[str, Any]] = {}
    if client_fn is not None:
        raw_res = client_fn(batch)
        if isinstance(raw_res, dict):
            fresh = {str(k): dict(v) for k, v in raw_res.items() if isinstance(v, dict)}
    else:
        api_id_raw = (os.environ.get("TG_API_ID") or os.environ.get("TELEGRAM_API_ID") or "").strip()
        api_hash = (os.environ.get("TG_API_HASH") or os.environ.get("TELEGRAM_API_HASH") or "").strip()
        if not api_id_raw.isdigit() or not api_hash or validated_session is None:
            logger.info("TG phone probe skipped: missing TG_API_ID/TG_API_HASH or isolated checker session")
            return output
        try:
            fresh = _run_coro_sync(
                _telethon_import_and_cleanup(
                    validated_session,
                    batch,
                    api_id=int(api_id_raw),
                    api_hash=api_hash,
                )
            )
        except Exception as exc:
            logger.warning("TG phone probe failed safely: %s", exc)
            fresh = {}

    if fresh:
        with _CACHE_LOCK:
            cache_data = _read_cache(resolved_cache)
            for ph, res in fresh.items():
                norm = _normalize_phone_e164(ph) or ph
                rec = {
                    "found": bool(res.get("found")),
                    "tg_username": str(res.get("tg_username") or "").strip().lstrip("@"),
                    "tg_id": res.get("tg_id"),
                    "tg_first_name": str(res.get("tg_first_name") or "").strip(),
                    "tg_last_name": str(res.get("tg_last_name") or "").strip(),
                    "tg_last_seen_bucket": str(res.get("tg_last_seen_bucket") or "").strip(),
                    "is_active_14d": bool(res.get("is_active_14d")),
                    "is_premium": bool(res.get("is_premium")),
                    "status": str(res.get("status") or ("found" if res.get("found") else "not_on_telegram")),
                    "cache_schema_v": CACHE_SCHEMA_VERSION,
                }
                output[norm] = {**rec, "cached": False}
                cache_data[norm] = {**rec, "cached_at": now_epoch}
            _write_cache_atomic(resolved_cache, cache_data)

    return output
