"""Headed Xvfb Chromium manager for Maritime X sidecar (persistent per-account profiles, zero CAPTCHA bypass)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse, urlunparse

DEFAULT_X_BASE_URL = "https://x.com"
DEFAULT_PROFILES_DIR = "/app/.browser-profiles"
DEFAULT_MAX_RSS_BYTES = 1536 * 1024 * 1024  # 1.5 GiB

_SAFE_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")

_LOGIN_PATH_TOKENS = (
    "/i/flow/login",
    "/login",
    "/account/access",
    "/account/login_challenge",
)
_CHALLENGE_TOKENS = (
    "attention required!",
    "just a moment...",
    "cf-turnstile",
    "cf-challenge",
    "arkose",
    "funcaptcha",
    "authenticate your account",
    "verify your identity",
    "confirm your email",
    "suspicious login prevented",
)
_RE_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_RE_URL_CREDS = re.compile(r"(https?|socks5h?)://[^:/\s]+:[^@/\s]+@")


class SessionExpiredError(RuntimeError):
    """Raised when an X account session is logged out or redirected to /login."""


class ChallengeBlockedError(SessionExpiredError):
    """Raised when X/Cloudflare/Arkose requires manual human intervention via noVNC."""


class BrowserUnavailableError(RuntimeError):
    """Raised when headed Chromium cannot start or connect."""


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Strip tokens and proxy credentials from logs and error messages."""
    cleaned = str(text or "")
    for secret in extra_secrets:
        tok = (secret or "").strip()
        if tok:
            cleaned = cleaned.replace(tok, "[redacted]")
    for env_key in ("X_SIDECAR_TOKEN", "X_NOVNC_PASSWORD", "NODEMAVEN_PROXY_PASSWORD"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            cleaned = cleaned.replace(val, "[redacted]")
    cleaned = _RE_BEARER.sub("Bearer [redacted]", cleaned)
    cleaned = _RE_URL_CREDS.sub(r"\1://[redacted]@", cleaned)
    return cleaned


def resolve_account_profile_dir(profiles_root: Path, account_id: str) -> Path:
    """Validate account_id and return a strictly contained per-account profile directory."""
    clean = str(account_id or "").strip()
    if not _SAFE_ACCOUNT_ID_RE.fullmatch(clean):
        raise ValueError("account_id must match ^[A-Za-z0-9_-]{1,64}$")
    root_resolved = profiles_root.resolve()
    target = (root_resolved / clean).resolve()
    if not target.is_relative_to(root_resolved) or target == root_resolved:
        raise ValueError("account profile path escapes profiles root")
    return target


def validate_x_handle(raw_handle: str) -> str:
    clean = str(raw_handle or "").strip().lstrip("@")
    if not _SAFE_X_HANDLE_RE.fullmatch(clean):
        raise ValueError("Invalid X handle")
    return clean


def is_login_or_challenge_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    path = (parsed.path or "").lower()
    return any(path.startswith(tok) or tok in path for tok in _LOGIN_PATH_TOKENS)


def is_challenge_page(title: str, body_snippet: str = "") -> bool:
    """Detect Arkose/Cloudflare/X security challenges without attempting any automated bypass."""
    combined = f"{title or ''}\n{body_snippet or ''}".casefold()
    return any(tok in combined for tok in _CHALLENGE_TOKENS)


def parse_proxy_settings(raw_proxy: str | None) -> dict[str, str] | None:
    """Parse optional 1:1 sticky proxy URL (e.g. NodeMaven) into Playwright proxy kwargs."""
    raw = (raw_proxy or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        parts = raw.split(":")
        if len(parts) == 4 and parts[1].isdigit():
            host, port, p_user, p_pass = parts
            return {
                "server": f"http://{host}:{port}",
                "username": p_user,
                "password": p_pass,
            }
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    if not parsed.hostname:
        raise ValueError("proxy_url must include a valid host")
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https", "socks5", "socks5h"}:
        raise ValueError(f"Unsupported proxy scheme: {scheme}")
    netloc = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
    cfg: dict[str, str] = {"server": urlunparse((scheme, netloc, "", "", "", ""))}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


def build_launch_options(
    profile_dir: Path,
    *,
    proxy: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build headed Xvfb Chromium launch kwargs matching SOFTUGC magos-sidecar canon."""
    kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": False,
        "no_viewport": True,
        "ignore_default_args": ["--enable-automation"],
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ],
    }
    if proxy is not None:
        kwargs["proxy"] = proxy
    return kwargs


class MaritimeXBrowserPool:
    """Manages per-account headed Chromium contexts on Maritime Xvfb with strict serialized per-account locking."""

    def __init__(
        self,
        *,
        profiles_root: Path | None = None,
        base_url: str = DEFAULT_X_BASE_URL,
    ) -> None:
        self.profiles_root = profiles_root or Path(
            os.environ.get("X_BROWSER_PROFILES_DIR") or DEFAULT_PROFILES_DIR
        )
        self.base_url = base_url.rstrip("/")
        self._playwright: Any = None
        self._contexts: dict[str, Any] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._statuses: dict[str, str] = {}

    def _lock_for(self, account_id: str) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[account_id] = lock
        return lock

    def account_statuses(self) -> dict[str, str]:
        return dict(self._statuses)

    async def _ensure_playwright(self) -> Any:
        if self._playwright is None:
            try:
                from playwright.async_api import async_playwright  # type: ignore
            except Exception as exc:
                raise BrowserUnavailableError(f"Playwright unavailable: {exc}") from exc
            self._playwright = await async_playwright().start()
        return self._playwright

    async def _ensure_context(self, account_id: str, proxy_url: str | None = None) -> Any:
        ctx = self._contexts.get(account_id)
        if ctx is not None:
            return ctx
        profile_dir = resolve_account_profile_dir(self.profiles_root, account_id)
        profile_dir.mkdir(parents=True, exist_ok=True)
        proxy_cfg = parse_proxy_settings(proxy_url)
        pw = await self._ensure_playwright()
        kwargs = build_launch_options(profile_dir, proxy=proxy_cfg)
        ctx = await pw.chromium.launch_persistent_context(**kwargs)
        self._contexts[account_id] = ctx
        self._statuses.setdefault(account_id, "unknown")
        return ctx

    async def open_login_for_novnc(self, account_id: str, proxy_url: str | None = None) -> dict[str, Any]:
        """Open X login flow inside headed Xvfb Chromium so the owner signs in manually via noVNC."""
        async with self._lock_for(account_id):
            ctx = await self._ensure_context(account_id, proxy_url=proxy_url)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"{self.base_url}/i/flow/login", wait_until="domcontentloaded")
            self._statuses[account_id] = "awaiting_novnc_login"
            return {
                "ok": True,
                "account_id": account_id,
                "status": "awaiting_novnc_login",
                "novnc_hint": "ssh -N -L 6080:127.0.0.1:6080 <maritime-host> -> http://127.0.0.1:6080/vnc.html",
            }

    async def send_dm(
        self,
        *,
        account_id: str,
        x_handle: str,
        dm_text: str,
        proxy_url: str | None = None,
        like_latest_post: bool = True,
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        """Execute pre-warm (optional like) + DM send inside the live headed X profile. Zero CAPTCHA bypass."""
        handle = validate_x_handle(x_handle)
        async with self._lock_for(account_id):
            ctx = await self._ensure_context(account_id, proxy_url=proxy_url)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            page.set_default_timeout(timeout_ms)

            await page.goto(f"{self.base_url}/{handle}", wait_until="domcontentloaded")
            await page.wait_for_timeout(1500)

            cur_url = str(page.url or "")
            title = ""
            body_snip = ""
            with contextlib.suppress(Exception):
                title = await page.title()
            with contextlib.suppress(Exception):
                body_snip = (await page.locator("body").inner_text(timeout=3000))[:600]

            if is_login_or_challenge_url(cur_url):
                self._statuses[account_id] = "session_expired"
                raise SessionExpiredError(
                    f"Account {account_id} redirected to login ({cur_url}); re-login manually via noVNC"
                )
            if is_challenge_page(title, body_snip):
                self._statuses[account_id] = "challenge_blocked"
                raise ChallengeBlockedError(
                    f"Account {account_id} hit X/Cloudflare challenge; solve manually via noVNC (0 bypass)"
                )

            pre_warm_liked = False
            if like_latest_post:
                with contextlib.suppress(Exception):
                    like_btn = page.locator('[data-testid="like"]').first
                    if await like_btn.count() > 0:
                        await like_btn.scroll_into_view_if_needed(timeout=4000)
                        await page.wait_for_timeout(800)
                        await like_btn.click(timeout=5000)
                        pre_warm_liked = True
                        await page.wait_for_timeout(1800)

            dm_btn = page.locator('[data-testid="sendDMFromProfile"]').first
            if await dm_btn.count() == 0:
                raise RuntimeError(f"Target @{handle} does not accept open DMs")
            await dm_btn.click()

            composer = page.locator('[data-testid="dmComposerTextInput"]').first
            await composer.wait_for(state="visible", timeout=timeout_ms)
            await composer.fill(dm_text)
            await page.wait_for_timeout(600)

            send_btn = page.locator('[data-testid="dmComposerSendButton"]').first
            await send_btn.wait_for(state="visible", timeout=timeout_ms)
            await send_btn.click()
            await page.wait_for_timeout(1800)

            self._statuses[account_id] = "authenticated"
            return {
                "ok": True,
                "delivered": True,
                "account_id": account_id,
                "x_handle": handle,
                "pre_warm_liked": pre_warm_liked,
                "session_status": "authenticated",
            }

    async def restart_account(self, account_id: str | None = None) -> dict[str, Any]:
        """Soft restart one or all Chromium contexts while preserving .browser-profiles on disk."""
        targets = [account_id] if account_id else list(self._contexts.keys())
        restarted: list[str] = []
        for acc in targets:
            if not acc:
                continue
            async with self._lock_for(acc):
                ctx = self._contexts.pop(acc, None)
                if ctx is not None:
                    with contextlib.suppress(Exception):
                        await ctx.close()
                    restarted.append(acc)
        return {"ok": True, "restarted": restarted}

    async def close(self) -> None:
        await self.restart_account(None)
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await self._playwright.stop()
            self._playwright = None
