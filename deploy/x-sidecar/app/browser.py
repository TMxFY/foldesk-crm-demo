"""Headed Xvfb Chromium manager for Maritime X sidecar (persistent per-account profiles, zero CAPTCHA bypass)."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import resource
import socket
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse, urlunparse

logger = logging.getLogger("softugc.x_sidecar.browser")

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
_RATE_LIMIT_PAGE_TOKENS = (
    "rate limit exceeded",
    "too many requests",
    "you have reached the limit for sending direct messages",
    "daily limit for sending",
    "something went wrong. try reloading",
)
_RE_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_RE_URL_CREDS = re.compile(r"(https?|socks5h?)://[^:/\s]+:[^@/\s]+@")


class SessionExpiredError(RuntimeError):
    """Raised when an X account session is logged out or redirected to /login."""


class ChallengeBlockedError(SessionExpiredError):
    """Raised when X/Cloudflare/Arkose requires manual human intervention via noVNC."""


class BrowserUnavailableError(RuntimeError):
    """Raised when headed Chromium cannot start or connect."""


class RateLimitedError(RuntimeError):
    """Raised when X returns an HTTP 429 or DM rate-limit signal for an account."""

    def __init__(self, message: str, *, retry_after_sec: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_sec = retry_after_sec


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Strip tokens and proxy credentials from logs and error messages."""
    cleaned = str(text or "")
    for secret in extra_secrets:
        tok = (secret or "").strip()
        if tok:
            cleaned = cleaned.replace(tok, "[redacted]")
    for env_key in (
        "X_SIDECAR_TOKEN",
        "CRMTG_REPORT_TOKEN",
        "X_NOVNC_PASSWORD",
        "NODEMAVEN_PROXY_PASSWORD",
    ):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            cleaned = cleaned.replace(val, "[redacted]")
    cleaned = _RE_BEARER.sub("Bearer [redacted]", cleaned)
    cleaned = _RE_URL_CREDS.sub(r"\1://[redacted]@", cleaned)
    return cleaned


_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "metadata",
        "metadata.goog",
        "metadata.google.internal",
        "instance-data",
    }
)
_REPORT_BLOCKED_IPV4_NETS = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
)
_REPORT_BLOCKED_IPV6_NETS = (ipaddress.IPv6Network("fe80::/10"),)


def validate_account_id(account_id: str) -> str:
    """Strip and validate account_id against strict allowlist regex."""
    clean = str(account_id or "").strip()
    if not _SAFE_ACCOUNT_ID_RE.fullmatch(clean):
        raise ValueError("account_id must match ^[A-Za-z0-9_-]{1,64}$")
    return clean


def resolve_account_profile_dir(profiles_root: Path, account_id: str) -> Path:
    """Validate account_id and return a strictly contained per-account profile directory."""
    clean = validate_account_id(account_id)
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


def is_rate_limit_page(title: str, body_snippet: str = "") -> bool:
    """Detect X rate-limit interstitials or DM limit banners."""
    combined = f"{title or ''}\n{body_snippet or ''}".casefold()
    return any(tok in combined for tok in _RATE_LIMIT_PAGE_TOKENS)


def _parse_ip_literal(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    candidate = str(host or "").strip().split("%", 1)[0]
    if not candidate:
        return None
    try:
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(candidate)
    except ValueError:
        try:
            packed = socket.inet_aton(candidate)
            ip = ipaddress.IPv4Address(packed)
        except OSError:
            return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_blocked_report_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_blocked_report_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and _is_blocked_report_ip(ip.sixtofour):
            return True
        if any(ip in net for net in _REPORT_BLOCKED_IPV6_NETS):
            return True
    else:
        if any(ip in net for net in _REPORT_BLOCKED_IPV4_NETS):
            return True
    return bool(ip.is_link_local or ip.is_unspecified or ip.is_multicast)


def _is_blocked_proxy_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_blocked_proxy_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and _is_blocked_proxy_ip(ip.sixtofour):
            return True
    return bool(
        ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or not ip.is_global
    )


def validate_report_url(report_url: str) -> str:
    """Validate callback report URL and block link-local, metadata, and unspecified IPs."""
    cleaned = str(report_url or "").strip()
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("report_url must be a valid http:// or https:// URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("report_url has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("report_url has an invalid port")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("report_url must not contain embedded credentials")
    host_bare = parsed.hostname.lower().rstrip(".")
    if (
        not host_bare
        or host_bare in _BLOCKED_METADATA_HOSTS
        or host_bare.endswith(".metadata.google.internal")
    ):
        raise ValueError("report_url host is blocked (metadata address)")
    ip = _parse_ip_literal(host_bare)
    if ip is not None and _is_blocked_report_ip(ip):
        raise ValueError(
            "report_url IP is blocked (link-local, metadata, or unspecified address)"
        )
    return cleaned


def url_origin(url: str) -> tuple[str, str, int]:
    """Return normalized (scheme, hostname, effective_port) origin tuple for a validated report_url."""
    cleaned = validate_report_url(url)
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


def resolve_allowed_report_url(
    requested_url: str | None,
    configured_url: str | None,
) -> str | None:
    """Pin report_url to configured CRMTG_REPORT_URL origin so Bearer token is never exfiltrated."""
    req = str(requested_url or "").strip()
    cfg = str(configured_url or "").strip()
    if not req:
        if not cfg:
            return None
        return validate_report_url(cfg)
    if not cfg:
        raise ValueError("report_url override rejected: CRMTG_REPORT_URL is not configured")
    validated_cfg = validate_report_url(cfg)
    validated_req = validate_report_url(req)
    if url_origin(validated_req) != url_origin(validated_cfg):
        raise ValueError("report_url origin must match configured CRMTG_REPORT_URL")
    return validated_req


def _validate_proxy_host(hostname: str) -> str:
    host = str(hostname or "").strip().lower()
    if not host or any(ch.isspace() or ord(ch) < 32 for ch in host):
        raise ValueError("proxy_url must include a valid host")
    host_bare = host.rstrip(".")
    if (
        not host_bare
        or host_bare == "localhost"
        or host_bare.endswith(".localhost")
        or host_bare.endswith(".local")
        or host_bare.endswith(".localdomain")
        or host_bare.endswith(".internal")
        or host_bare in _BLOCKED_METADATA_HOSTS
    ):
        raise ValueError("proxy_url host is forbidden (localhost/local/internal)")
    ip = _parse_ip_literal(host_bare)
    if ip is not None:
        if _is_blocked_proxy_ip(ip):
            raise ValueError(
                "proxy_url IP is forbidden (loopback/link-local/private/multicast/unspecified)"
            )
        return str(ip)
    if "." not in host_bare:
        raise ValueError("proxy_url host must be a public FQDN or public IP")
    return host


def extract_proxy_secrets(raw_proxy: str | None) -> tuple[str, ...]:
    """Safely extract proxy password tokens (encoded and decoded) for secret redaction."""
    raw = str(raw_proxy or "").strip()
    if not raw:
        return ()
    secrets: list[str] = []
    if "://" not in raw:
        parts = raw.split(":")
        if len(parts) == 4 and parts[1].isdigit():
            if len(parts[3].strip()) >= 3:
                secrets.append(parts[3].strip())
            return tuple(secrets)
        candidate = f"http://{raw}"
    else:
        candidate = raw
    try:
        parsed = urlparse(candidate)
        if parsed.password:
            for val in (parsed.password, unquote(parsed.password)):
                tok = val.strip()
                if len(tok) >= 3 and tok not in secrets:
                    secrets.append(tok)
    except Exception:
        pass
    return tuple(secrets)


def parse_proxy_settings(raw_proxy: str | None) -> dict[str, str] | None:
    """Parse optional 1:1 sticky proxy URL (e.g. NodeMaven) into Playwright proxy kwargs."""
    raw = (raw_proxy or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        parts = raw.split(":")
        if len(parts) == 4 and parts[1].isdigit():
            host, port_str, p_user, p_pass = parts
            clean_host = _validate_proxy_host(host)
            port_int = int(port_str)
            if not (1 <= port_int <= 65535):
                raise ValueError("proxy_url port out of range")
            host_netloc = f"[{clean_host}]" if ":" in clean_host else clean_host
            cfg_4: dict[str, str] = {"server": f"http://{host_netloc}:{port_int}"}
            if p_user:
                cfg_4["username"] = p_user
            if p_pass:
                cfg_4["password"] = p_pass
            return cfg_4
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https", "socks5", "socks5h"}:
        raise ValueError(f"Unsupported proxy scheme: {scheme}")
    if not parsed.hostname:
        raise ValueError("proxy_url must include a valid host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("proxy_url has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("proxy_url port out of range")
    clean_host = _validate_proxy_host(parsed.hostname)
    host_netloc = f"[{clean_host}]" if ":" in clean_host else clean_host
    netloc = f"{host_netloc}:{port}" if port is not None else host_netloc
    cfg: dict[str, str] = {"server": urlunparse((scheme, netloc, "", "", "", ""))}
    if parsed.username:
        cfg["username"] = unquote(parsed.username)
    if parsed.password:
        cfg["password"] = unquote(parsed.password)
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


def should_soft_restart(
    *,
    now_utc: datetime,
    last_restart_date: date | None,
    rss_bytes: int | None,
    max_rss_bytes: int = DEFAULT_MAX_RSS_BYTES,
    window_hour: int = 3,
    window_minute: int = 30,
    window_span_minutes: int = 5,
) -> str | None:
    """Return soft-restart trigger reason (`rss_limit` or `scheduled_0330_utc`), else None."""
    if rss_bytes is not None and max_rss_bytes > 0 and rss_bytes > max_rss_bytes:
        return "rss_limit"
    utc_dt = now_utc.astimezone(UTC) if now_utc.tzinfo is not None else now_utc
    if (
        utc_dt.hour == window_hour
        and window_minute <= utc_dt.minute < (window_minute + window_span_minutes)
        and last_restart_date != utc_dt.date()
    ):
        return "scheduled_0330_utc"
    return None


def _read_proc_vmrss_kb(status_path: Path) -> int:
    try:
        text = status_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return 0


def read_process_tree_rss_bytes() -> int | None:
    """Read combined RSS bytes for this process and descendant Chromium processes via `/proc`."""
    proc_root = Path("/proc")
    if proc_root.is_dir():
        my_pid = os.getpid()
        children_by_ppid: dict[int, list[int]] = {}
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_txt.rfind(")")
                if rparen != -1:
                    fields = stat_txt[rparen + 2 :].split()
                    if len(fields) >= 2:
                        ppid = int(fields[1])
                        children_by_ppid.setdefault(ppid, []).append(pid)
            except (OSError, ValueError):
                continue

        total_kb = 0
        queue = [my_pid]
        visited: set[int] = set()
        while queue:
            cur = queue.pop()
            if cur in visited:
                continue
            visited.add(cur)
            total_kb += _read_proc_vmrss_kb(proc_root / str(cur) / "status")
            queue.extend(children_by_ppid.get(cur, ()))
        if total_kb > 0:
            return total_kb * 1024

    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if usage <= 0:
        return None
    return usage if sys.platform == "darwin" else usage * 1024


async def post_crmtg_report(
    report_url: str | None,
    api_token: str | None,
    payload: Mapping[str, Any],
    *,
    timeout_sec: float = 10.0,
    client: Any | None = None,
) -> bool:
    """Optionally POST a DM/session outcome back to crmtg `POST /api/x-dm/report` (fail-soft)."""
    url = str(report_url or "").strip()
    if not url:
        return False

    tok = str(api_token or "").strip()
    try:
        url = validate_report_url(url)
    except ValueError as exc:
        logger.warning(
            "Skipping crmtg report callback: %s url=%s",
            redact_secrets(str(exc), extra_secrets=(tok,)),
            redact_secrets(url, extra_secrets=(tok,)),
        )
        return False

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    body = dict(payload)
    try:
        if client is not None:
            resp = await client.post(url, json=body, headers=headers)
        else:
            import httpx

            async with httpx.AsyncClient(
                timeout=float(timeout_sec), follow_redirects=False
            ) as http_client:
                resp = await http_client.post(url, json=body, headers=headers)
        status_code = int(getattr(resp, "status_code", 0) or 0)
        if 200 <= status_code < 300:
            return True
        resp_text = str(getattr(resp, "text", "") or "")[:300]
        logger.warning(
            "crmtg report callback failed status=%s url=%s body=%s",
            status_code,
            redact_secrets(url, extra_secrets=(tok,)),
            redact_secrets(resp_text, extra_secrets=(tok,)),
        )
        return False
    except Exception as exc:
        logger.warning(
            "crmtg report callback error url=%s err=%s",
            redact_secrets(url, extra_secrets=(tok,)),
            redact_secrets(str(exc), extra_secrets=(tok,)),
        )
        return False


class MaritimeXBrowserPool:
    """Manages per-account headed Chromium contexts on Maritime Xvfb with strict serialized per-account locking."""

    def __init__(
        self,
        *,
        profiles_root: Path | None = None,
        base_url: str = DEFAULT_X_BASE_URL,
        max_rss_bytes: int = DEFAULT_MAX_RSS_BYTES,
        rss_reader: Callable[[], int | None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.profiles_root = profiles_root or Path(
            os.environ.get("X_BROWSER_PROFILES_DIR") or DEFAULT_PROFILES_DIR
        )
        self.base_url = base_url.rstrip("/")
        self._max_rss_bytes = int(max_rss_bytes)
        self._rss_reader = rss_reader or read_process_tree_rss_bytes
        self._clock = clock or (lambda: datetime.now(UTC))

        self._playwright: Any = None
        self._contexts: dict[str, Any] = {}
        self._context_proxies: dict[str, dict[str, str] | None] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._statuses: dict[str, str] = {}
        self._last_restart_date: date | None = None
        self._last_restart_utc: str | None = None
        self._last_restart_reason: str | None = None
        self._maint_task: asyncio.Task[None] | None = None

    @property
    def last_soft_restart_utc(self) -> str | None:
        return self._last_restart_utc

    @property
    def last_soft_restart_reason(self) -> str | None:
        return self._last_restart_reason

    def _lock_for(self, account_id: str) -> asyncio.Lock:
        clean_id = validate_account_id(account_id)
        lock = self._locks.get(clean_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[clean_id] = lock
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
        clean_id = validate_account_id(account_id)
        profile_dir = resolve_account_profile_dir(self.profiles_root, clean_id)
        proxy_cfg = parse_proxy_settings(proxy_url)

        ctx = self._contexts.get(clean_id)
        if ctx is not None:
            cached_proxy = self._context_proxies.get(clean_id)
            if cached_proxy == proxy_cfg:
                return ctx
            logger.info(
                "Proxy configuration changed for account=%s; recreating Chromium context",
                clean_id,
            )
            self._contexts.pop(clean_id, None)
            self._context_proxies.pop(clean_id, None)
            with contextlib.suppress(Exception):
                await ctx.close()

        profile_dir.mkdir(parents=True, exist_ok=True)
        pw = await self._ensure_playwright()
        kwargs = build_launch_options(
            profile_dir,
            proxy=dict(proxy_cfg) if proxy_cfg is not None else None,
        )
        ctx = await pw.chromium.launch_persistent_context(**kwargs)
        self._contexts[clean_id] = ctx
        self._context_proxies[clean_id] = dict(proxy_cfg) if proxy_cfg is not None else None
        self._statuses.setdefault(clean_id, "unknown")
        return ctx

    async def open_login_for_novnc(self, account_id: str, proxy_url: str | None = None) -> dict[str, Any]:
        """Open X login flow inside headed Xvfb Chromium so the owner signs in manually via noVNC."""
        clean_id = validate_account_id(account_id)
        resolve_account_profile_dir(self.profiles_root, clean_id)
        parse_proxy_settings(proxy_url)
        async with self._lock_for(clean_id):
            ctx = await self._ensure_context(clean_id, proxy_url=proxy_url)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"{self.base_url}/i/flow/login", wait_until="domcontentloaded")
            self._statuses[clean_id] = "awaiting_novnc_login"
            return {
                "ok": True,
                "account_id": clean_id,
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
        clean_id = validate_account_id(account_id)
        resolve_account_profile_dir(self.profiles_root, clean_id)
        handle = validate_x_handle(x_handle)
        parse_proxy_settings(proxy_url)
        async with self._lock_for(clean_id):
            ctx = await self._ensure_context(clean_id, proxy_url=proxy_url)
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
                self._statuses[clean_id] = "session_expired"
                raise SessionExpiredError(
                    f"Account {clean_id} redirected to login ({cur_url}); re-login manually via noVNC"
                )
            if is_challenge_page(title, body_snip):
                self._statuses[clean_id] = "challenge_blocked"
                raise ChallengeBlockedError(
                    f"Account {clean_id} hit X/Cloudflare challenge; solve manually via noVNC (0 bypass)"
                )
            if is_rate_limit_page(title, body_snip):
                raise RateLimitedError(
                    f"Account {clean_id} hit X rate limit on @{handle}"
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

            alert_snip = ""
            with contextlib.suppress(Exception):
                alert = page.locator('[role="alert"]').first
                if await alert.count() > 0:
                    alert_snip = (await alert.inner_text(timeout=1500))[:400]
            if alert_snip and is_rate_limit_page("", alert_snip):
                raise RateLimitedError(
                    f"Account {clean_id} hit X DM rate limit toast: {alert_snip}"
                )

            self._statuses[clean_id] = "authenticated"
            return {
                "ok": True,
                "delivered": True,
                "account_id": clean_id,
                "x_handle": handle,
                "pre_warm_liked": pre_warm_liked,
                "session_status": "authenticated",
            }

    async def restart_account(
        self,
        account_id: str | None = None,
        *,
        reason: str = "manual",
    ) -> dict[str, Any]:
        """Soft restart one or all Chromium contexts while preserving .browser-profiles on disk."""
        if account_id is not None:
            clean_id = validate_account_id(account_id)
            resolve_account_profile_dir(self.profiles_root, clean_id)
            targets = [clean_id]
        else:
            targets = list(self._contexts.keys())
        restarted: list[str] = []
        for acc in targets:
            if not acc or (acc not in self._contexts and acc not in self._locks):
                continue
            async with self._lock_for(acc):
                ctx = self._contexts.pop(acc, None)
                self._context_proxies.pop(acc, None)
                if ctx is not None:
                    with contextlib.suppress(Exception):
                        await ctx.close()
                    restarted.append(acc)
        now = self._clock()
        utc_now = now.astimezone(UTC) if now.tzinfo is not None else now
        if account_id is None or reason in {"scheduled_0330_utc", "rss_limit"}:
            self._last_restart_date = utc_now.date()
        self._last_restart_utc = utc_now.isoformat().replace("+00:00", "Z")
        self._last_restart_reason = reason
        return {
            "ok": True,
            "restarted": restarted,
            "reason": reason,
            "profiles_dir": str(self.profiles_root),
            "last_soft_restart_utc": self._last_restart_utc,
        }

    async def run_maintenance_tick(
        self, now_utc: datetime | None = None
    ) -> dict[str, Any] | None:
        """Check scheduled `03:30 UTC` quiet window or `> 1.5 GiB` RSS trigger and soft-restart."""
        now = now_utc or self._clock()
        rss_bytes = self._rss_reader()
        trigger = should_soft_restart(
            now_utc=now,
            last_restart_date=self._last_restart_date,
            rss_bytes=rss_bytes,
            max_rss_bytes=self._max_rss_bytes,
        )
        if trigger is None:
            return None
        logger.info(
            "Triggering soft Chromium restart reason=%s rss_bytes=%s profiles_dir=%s",
            trigger,
            rss_bytes,
            self.profiles_root,
        )
        return await self.restart_account(None, reason=trigger)

    def start_maintenance_loop(self, *, interval_sec: float = 60.0) -> None:
        """Start periodic background soft-restart check loop."""
        if self._maint_task is not None and not self._maint_task.done():
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(max(1.0, float(interval_sec)))
                with contextlib.suppress(Exception):
                    await self.run_maintenance_tick()

        self._maint_task = asyncio.create_task(_loop(), name="x-sidecar-browser-maintenance")

    async def stop_maintenance_loop(self) -> None:
        """Stop background soft-restart loop."""
        if self._maint_task is not None:
            self._maint_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._maint_task
            self._maint_task = None

    async def close(self) -> None:
        await self.stop_maintenance_loop()
        await self.restart_account(None, reason="shutdown")
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await self._playwright.stop()
            self._playwright = None
