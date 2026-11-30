"""Headed X DM inbound reply poller for Maritime x-sidecar (Global Reply-Stop trigger)."""

from __future__ import annotations

import contextlib
import inspect
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

import httpx

try:
    from .browser import (
        ChallengeBlockedError,
        DEFAULT_X_BASE_URL,
        MaritimeXBrowserPool,
        RateLimitedError,
        SessionExpiredError,
        extract_proxy_secrets,
        is_challenge_page,
        is_login_or_challenge_url,
        is_rate_limit_page,
        redact_secrets,
        validate_account_id,
        validate_report_url,
        validate_x_handle,
    )
except ImportError:  # pragma: no cover - fallback when loaded outside package context
    from app.browser import (  # type: ignore[no-redef]
        ChallengeBlockedError,
        DEFAULT_X_BASE_URL,
        MaritimeXBrowserPool,
        RateLimitedError,
        SessionExpiredError,
        extract_proxy_secrets,
        is_challenge_page,
        is_login_or_challenge_url,
        is_rate_limit_page,
        redact_secrets,
        validate_account_id,
        validate_report_url,
        validate_x_handle,
    )

MAX_SNIPPET_CHARS = 280
DEFAULT_POLL_TIMEOUT_MS = 25000

_SELF_SNIPPET_PREFIX_RE = re.compile(
    r"^(?:(?:you|вы)\s*:|you\s+sent\b|вы\s+отправили\b)",
    re.IGNORECASE,
)
_OUTBOUND_DIRECTIONS = frozenset({"out", "outbound", "sent", "self", "outgoing"})
_SELF_SENDERS = frozenset({"self", "me", "you", "вы"})

_EXTRACT_DM_THREADS_JS = r"""
() => {
  const RESERVED = new Set([
    "home", "explore", "notifications", "messages", "i", "search",
    "settings", "compose", "login", "logout", "signup", "tos", "privacy",
    "account", "intent", "share", "hashtag", "lists", "bookmarks", "jobs",
  ]);
  const SELF_RE = /^(?:(?:you|вы)\s*:|you\s+sent\b|вы\s+отправили\b)/i;
  const HANDLE_SPAN_RE = /^@([A-Za-z0-9_]{1,15})$/;
  const HREF_HANDLE_RE = /^\/([A-Za-z0-9_]{1,15})(?:\/)?$/;

  const rows = Array.from(
    document.querySelectorAll('[data-testid="conversation"], [data-testid="DMInboxRow"]')
  );
  const results = [];
  for (const row of rows) {
    if (!row) continue;
    const style = window.getComputedStyle ? window.getComputedStyle(row) : null;
    if (style && (style.display === "none" || style.visibility === "hidden")) {
      continue;
    }

    let handle = "";
    const spans = Array.from(row.querySelectorAll("span"));
    for (const sp of spans) {
      const txt = (sp.textContent || "").trim();
      const m = HANDLE_SPAN_RE.exec(txt);
      if (m) {
        handle = m[1];
        break;
      }
    }
    if (!handle) {
      const links = Array.from(row.querySelectorAll("a[href]"));
      for (const a of links) {
        const href = (a.getAttribute("href") || "").trim();
        const m = HREF_HANDLE_RE.exec(href);
        if (m && !RESERVED.has(m[1].toLowerCase())) {
          handle = m[1];
          break;
        }
      }
    }
    if (!handle) continue;

    const timeEl = row.querySelector("time");
    const timeText = timeEl ? (timeEl.textContent || "").trim() : "";
    const timestamp = timeEl
      ? (timeEl.getAttribute("datetime") || timeText).trim()
      : "";

    let snippet = "";
    const snippetEl = row.querySelector('[data-testid="tweetText"]');
    if (snippetEl) {
      snippet = (snippetEl.innerText || snippetEl.textContent || "").trim();
    } else {
      const lines = (row.innerText || row.textContent || "")
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean);
      const handleLower = "@" + handle.toLowerCase();
      const handleIdx = lines.findIndex((line) => line.toLowerCase() === handleLower);
      const isMetaLine = (line) => {
        const low = line.toLowerCase();
        if (low === handleLower || low === handle.toLowerCase()) return true;
        if (line === "·" || line === "•" || line === "-") return true;
        if (timeText && line === timeText) return true;
        if (low === "unread") return true;
        return false;
      };
      if (handleIdx >= 0) {
        const msgLines = lines.slice(handleIdx + 1).filter((line) => !isMetaLine(line));
        snippet = msgLines.join(" ").trim();
      } else {
        const filtered = lines.filter((line) => !isMetaLine(line));
        if (filtered.length >= 2) {
          snippet = filtered.slice(1).join(" ").trim();
        }
      }
    }

    const rowAria = (row.getAttribute("aria-label") || "").trim();
    let unread =
      Boolean(
        row.querySelector(
          '[data-testid="unreadIndicator"], [aria-label*="Unread" i], [aria-label*="unread" i]'
        )
      ) || /\bunread\b/i.test(rowAria);

    if (!unread && snippetEl && window.getComputedStyle) {
      const fw = window.getComputedStyle(snippetEl).fontWeight;
      if (fw === "bold" || Number(fw) >= 700) {
        unread = true;
      }
    }

    const isSelf = SELF_RE.test(snippet);
    results.push({
      x_handle: handle,
      snippet: snippet,
      unread: unread,
      is_self: isSelf,
      is_inbound: !isSelf,
      timestamp: timestamp,
    });
  }
  return results;
}
"""


def _validate_account_id(account_id: str) -> str:
    return validate_account_id(account_id)


def _validate_report_url(report_url: str) -> str:
    return validate_report_url(report_url)


def _normalize_handle_set(raw_handles: Iterable[str] | None) -> set[str] | None:
    if raw_handles is None:
        return None
    items: Iterable[Any] = [raw_handles] if isinstance(raw_handles, str) else raw_handles
    normalized: set[str] = set()
    for item in items:
        try:
            normalized.add(validate_x_handle(str(item)).lower())
        except ValueError:
            continue
    return normalized


def _normalize_optional_handle(raw_handle: str | None) -> str:
    if not raw_handle:
        return ""
    try:
        return validate_x_handle(str(raw_handle)).lower()
    except ValueError:
        return ""


def parse_inbound_dm_threads(
    raw_threads: Sequence[Mapping[str, Any]],
    *,
    known_handles: set[str] | Iterable[str] | None = None,
    self_handle: str | None = None,
) -> list[dict[str, Any]]:
    """Parse scraped X /messages rows into clean, deduplicated inbound peer replies.

    Pure and deterministic:
    - Filters out empty, malformed, self/outbound, invalid-handle, and duplicate rows.
    - When `known_handles` is provided (including an empty set), restricts output to
      matching handles (case-insensitive, `@` prefix tolerated).
    - Collapses whitespace and trims snippets to <= 280 characters.
    """
    normalized_known = _normalize_handle_set(known_handles)
    norm_self = _normalize_optional_handle(self_handle)
    seen: set[str] = set()
    parsed: list[dict[str, Any]] = []

    for row in raw_threads or ():
        if not isinstance(row, Mapping):
            continue

        if row.get("is_self") or row.get("from_self") or row.get("is_outbound"):
            continue
        if "is_inbound" in row and row.get("is_inbound") is False:
            continue

        direction = str(row.get("direction") or "").strip().lower()
        if direction in _OUTBOUND_DIRECTIONS:
            continue

        raw_sender = str(row.get("sender") or row.get("last_sender") or "").strip().lstrip("@").lower()
        if raw_sender in _SELF_SENDERS or (norm_self and raw_sender == norm_self):
            continue

        raw_handle = ""
        for key in ("x_handle", "handle", "peer_handle", "username"):
            val = row.get(key)
            if val is not None and str(val).strip():
                raw_handle = str(val).strip()
                break
        if not raw_handle:
            continue

        try:
            handle = validate_x_handle(raw_handle)
        except ValueError:
            continue

        handle_key = handle.lower()
        row_self = _normalize_optional_handle(
            str(row.get("self_handle") or row.get("account_handle") or "")
        )
        if (norm_self and handle_key == norm_self) or (row_self and handle_key == row_self):
            continue

        if normalized_known is not None and handle_key not in normalized_known:
            continue

        raw_snippet = ""
        for key in ("snippet", "last_message", "message", "text"):
            val = row.get(key)
            if val is not None and str(val).strip():
                raw_snippet = str(val)
                break
        snippet = re.sub(r"\s+", " ", raw_snippet).strip()
        if not snippet:
            continue
        if _SELF_SNIPPET_PREFIX_RE.match(snippet):
            continue

        if len(snippet) > MAX_SNIPPET_CHARS:
            snippet = snippet[:MAX_SNIPPET_CHARS].rstrip()
        if not snippet:
            continue

        if handle_key in seen:
            continue
        seen.add(handle_key)

        item: dict[str, Any] = {
            "x_handle": handle,
            "snippet": snippet,
            "unread": bool(row.get("unread", False)),
        }
        ts = str(row.get("timestamp") or row.get("time") or "").strip()
        if ts:
            item["timestamp"] = ts
        parsed.append(item)

    return parsed


def _accepts_fourth_positional_arg(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 4 and positional[3].default is inspect.Parameter.empty


async def _invoke_http_post_fn(
    http_post_fn: Callable[..., Any],
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_sec: float,
) -> Any:
    if _accepts_fourth_positional_arg(http_post_fn):
        res = http_post_fn(url, payload, headers, timeout_sec)
    else:
        res = http_post_fn(url, payload, headers)
    if inspect.isawaitable(res):
        res = await res
    return res


async def _post_reply_reports(
    *,
    account_id: str,
    replies: Sequence[Mapping[str, Any]],
    report_url: str,
    api_token: str,
    http_post_fn: Callable[..., Any] | None,
    timeout_sec: float,
    extra_redaction_secrets: Sequence[str] = (),
) -> tuple[list[str], list[dict[str, str]]]:
    reported: list[str] = []
    report_errors: list[dict[str, str]] = []
    if not replies:
        return reported, report_errors

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_token:
        headers["Authorization"] = f"Bearer {api_token}"

    extra_secrets = tuple(
        s for s in (api_token, *extra_redaction_secrets) if s
    )

    if http_post_fn is not None:
        for reply in replies:
            handle = str(reply["x_handle"])
            payload = {
                "event": "replied",
                "account_id": account_id,
                "x_handle": handle,
                "snippet": str(reply["snippet"]),
            }
            try:
                await _invoke_http_post_fn(http_post_fn, report_url, payload, headers, timeout_sec)
                reported.append(handle)
            except Exception as exc:
                report_errors.append(
                    {
                        "x_handle": handle,
                        "error": redact_secrets(str(exc), extra_secrets=extra_secrets),
                    }
                )
        return reported, report_errors

    async with httpx.AsyncClient(timeout=timeout_sec, follow_redirects=False) as client:
        for reply in replies:
            handle = str(reply["x_handle"])
            payload = {
                "event": "replied",
                "account_id": account_id,
                "x_handle": handle,
                "snippet": str(reply["snippet"]),
            }
            try:
                resp = await client.post(report_url, json=payload, headers=headers)
                resp.raise_for_status()
                reported.append(handle)
            except Exception as exc:
                report_errors.append(
                    {
                        "x_handle": handle,
                        "error": redact_secrets(str(exc), extra_secrets=extra_secrets),
                    }
                )

    return reported, report_errors


def _set_pool_status(pool: Any, account_id: str, status: str) -> None:
    statuses = getattr(pool, "_statuses", None)
    if isinstance(statuses, dict):
        statuses[account_id] = status


def _accepts_proxy_url_kwarg(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "proxy_url":
            return True
    return False


async def _acquire_account_context(pool: Any, account_id: str, proxy_url: str | None) -> Any:
    ensure_fn = (
        getattr(pool, "_ensure_context", None)
        or getattr(pool, "ensure_context", None)
        or getattr(pool, "get_context", None)
    )
    if not callable(ensure_fn):
        raise TypeError("pool must expose _ensure_context(account_id)")
    if proxy_url is not None or _accepts_proxy_url_kwarg(ensure_fn):
        return await ensure_fn(account_id, proxy_url=proxy_url)
    return await ensure_fn(account_id)


async def poll_account_replies(
    pool: MaritimeXBrowserPool | Any,
    account_id: str,
    *,
    known_handles: set[str] | Iterable[str] | None = None,
    report_url: str | None = None,
    api_token: str | None = None,
    http_post_fn: Callable[..., Any] | None = None,
    timeout_ms: int = DEFAULT_POLL_TIMEOUT_MS,
    proxy_url: str | None = None,
    self_handle: str | None = None,
) -> dict[str, Any]:
    """Poll headed Chromium `https://x.com/messages` for inbound DM replies and report to crmtg.

    Fail-closed on session loss, rate limits, or security challenges (zero CAPTCHA bypass):
    - Raises `ChallengeBlockedError` on Arkose/Cloudflare/X identity challenge pages.
    - Raises `SessionExpiredError` on `/login`, `/i/flow/login`, `/account/access` redirects.
    - Raises `RateLimitedError` on X rate-limit interstitials.
    """
    clean_account_id = _validate_account_id(account_id)
    eff_timeout_ms = max(1000, int(timeout_ms))
    resolved_report_url = (
        _validate_report_url(report_url) if str(report_url or "").strip() else None
    )
    resolved_token = str(
        api_token if api_token is not None else (os.environ.get("X_SIDECAR_TOKEN") or "")
    ).strip()

    base_url = str(getattr(pool, "base_url", None) or DEFAULT_X_BASE_URL).rstrip("/")
    messages_url = f"{base_url}/messages"

    lock_for = getattr(pool, "_lock_for", None)
    lock_cm = lock_for(clean_account_id) if callable(lock_for) else contextlib.nullcontext()

    async with lock_cm:
        ctx = await _acquire_account_context(pool, clean_account_id, proxy_url)
        pages = getattr(ctx, "pages", None) or []
        page = pages[0] if pages else await ctx.new_page()
        if hasattr(page, "set_default_timeout"):
            page.set_default_timeout(eff_timeout_ms)

        await page.goto(messages_url, wait_until="domcontentloaded")
        if hasattr(page, "wait_for_timeout"):
            await page.wait_for_timeout(1500)

        cur_url = str(getattr(page, "url", "") or "")
        title = ""
        body_snip = ""
        if hasattr(page, "title"):
            with contextlib.suppress(Exception):
                title = str(await page.title() or "")
        if hasattr(page, "locator"):
            with contextlib.suppress(Exception):
                body_snip = str(
                    await page.locator("body").inner_text(timeout=min(3000, eff_timeout_ms)) or ""
                )[:600]
        elif hasattr(page, "content"):
            with contextlib.suppress(Exception):
                body_snip = str(await page.content() or "")[:600]

        if is_challenge_page(title, body_snip):
            _set_pool_status(pool, clean_account_id, "challenge_blocked")
            raise ChallengeBlockedError(
                f"Account {clean_account_id} hit X/Cloudflare challenge; solve manually via noVNC (0 bypass)"
            )
        if is_login_or_challenge_url(cur_url):
            _set_pool_status(pool, clean_account_id, "session_expired")
            raise SessionExpiredError(
                f"Account {clean_account_id} redirected to login ({cur_url}); re-login manually via noVNC"
            )
        if is_rate_limit_page(title, body_snip):
            raise RateLimitedError(
                f"Account {clean_account_id} hit X rate limit while polling /messages"
            )

        if hasattr(page, "locator"):
            with contextlib.suppress(Exception):
                await page.locator('[data-testid="conversation"]').first.wait_for(
                    state="visible",
                    timeout=min(5000, eff_timeout_ms),
                )

        raw_evaluated = await page.evaluate(_EXTRACT_DM_THREADS_JS)
        raw_threads: Sequence[Mapping[str, Any]] = (
            raw_evaluated if isinstance(raw_evaluated, (list, tuple)) else ()
        )
        _set_pool_status(pool, clean_account_id, "authenticated")

    replies = parse_inbound_dm_threads(
        raw_threads,
        known_handles=known_handles,
        self_handle=self_handle,
    )

    reported: list[str] = []
    report_errors: list[dict[str, str]] = []
    if resolved_report_url is not None and replies:
        reported, report_errors = await _post_reply_reports(
            account_id=clean_account_id,
            replies=replies,
            report_url=resolved_report_url,
            api_token=resolved_token,
            http_post_fn=http_post_fn,
            timeout_sec=max(5.0, eff_timeout_ms / 1000.0),
            extra_redaction_secrets=extract_proxy_secrets(proxy_url),
        )

    return {
        "ok": True,
        "account_id": clean_account_id,
        "session_status": "authenticated",
        "replies": replies,
        "replies_found": len(replies),
        "reported": reported,
        "reported_count": len(reported),
        "report_errors": report_errors,
    }
