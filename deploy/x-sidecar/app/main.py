"""FastAPI HTTP server for Maritime X Outreach Sidecar (Xvfb + noVNC + per-account Chromium)."""

from __future__ import annotations

import hmac
import importlib
import importlib.util
import logging
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

try:
    from .browser import (
        BrowserUnavailableError,
        ChallengeBlockedError,
        DEFAULT_PROFILES_DIR,
        DEFAULT_X_BASE_URL,
        MaritimeXBrowserPool,
        RateLimitedError,
        SessionExpiredError,
        extract_proxy_secrets,
        parse_proxy_settings,
        post_crmtg_report,
        read_process_tree_rss_bytes,
        redact_secrets,
        resolve_account_profile_dir,
        resolve_allowed_report_url,
        validate_account_id,
        validate_report_url,
    )
except ImportError:
    from app.browser import (  # type: ignore[no-redef]
        BrowserUnavailableError,
        ChallengeBlockedError,
        DEFAULT_PROFILES_DIR,
        DEFAULT_X_BASE_URL,
        MaritimeXBrowserPool,
        RateLimitedError,
        SessionExpiredError,
        extract_proxy_secrets,
        parse_proxy_settings,
        post_crmtg_report,
        read_process_tree_rss_bytes,
        redact_secrets,
        resolve_account_profile_dir,
        resolve_allowed_report_url,
        validate_account_id,
        validate_report_url,
    )

try:
    from .rate_limit import AdaptiveRateLimiter, is_rate_limit_signal
except ImportError:
    try:
        from app.rate_limit import (  # type: ignore[no-redef]
            AdaptiveRateLimiter,
            is_rate_limit_signal,
        )
    except ImportError:
        _rl_path = Path(__file__).resolve().with_name("rate_limit.py")
        _rl_spec = importlib.util.spec_from_file_location("_x_sidecar_rate_limit", _rl_path)
        if _rl_spec is None or _rl_spec.loader is None:
            raise ImportError(f"Unable to load sidecar rate_limit module from {_rl_path}")
        _rl_mod = importlib.util.module_from_spec(_rl_spec)
        sys.modules[_rl_spec.name] = _rl_mod
        _rl_spec.loader.exec_module(_rl_mod)
        AdaptiveRateLimiter = _rl_mod.AdaptiveRateLimiter  # type: ignore[assignment]
        is_rate_limit_signal = _rl_mod.is_rate_limit_signal  # type: ignore[assignment]

logger = logging.getLogger("softugc.x_sidecar.main")

_LEGACY_BRAND_RE = re.compile(r"creator\s*os", re.IGNORECASE)


class PreWarmIn(BaseModel):
    enabled: bool = True
    like_latest_post: bool = True


class SendDMIn(BaseModel):
    account_id: str = Field(..., min_length=1, max_length=64)
    x_handle: str = Field(..., min_length=1, max_length=64)
    dm_text: str = Field(..., min_length=1, max_length=2000)
    proxy_url: str | None = None
    x_blue: bool = True
    lead_id: int | None = None
    pre_warm: PreWarmIn = Field(default_factory=PreWarmIn)


class PollRepliesIn(BaseModel):
    account_id: str = Field(..., min_length=1, max_length=64)
    known_handles: list[str] | None = None
    report_url: str | None = None
    proxy_url: str | None = None
    timeout_ms: int = Field(default=25000, ge=1000, le=120000)


class OpenLoginIn(BaseModel):
    proxy_url: str | None = None


class RestartIn(BaseModel):
    account_id: str | None = None


def _require_bearer_token(authorization: str | None = Header(default=None)) -> None:
    expected = (os.environ.get("X_SIDECAR_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="X_SIDECAR_TOKEN is not configured (fail-closed)",
        )
    raw = str(authorization or "").strip()
    if not raw.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    token = raw[7:].strip()
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Invalid Bearer token")


def _load_reply_poller() -> Callable[..., Awaitable[dict[str, Any]]] | None:
    """Lazy-import `app.reply_poller.poll_account_replies` without hard dependency at startup."""
    mod: Any = None
    if "app.reply_poller" in sys.modules:
        mod = sys.modules["app.reply_poller"]
        if mod is None:
            return None
    else:
        if __package__ and __package__ != "app":
            try:
                mod = importlib.import_module(".reply_poller", package=__package__)
            except ImportError:
                mod = None
        if mod is None:
            try:
                mod = importlib.import_module("app.reply_poller")
            except ImportError:
                mod = None
        if mod is None:
            sibling = Path(__file__).resolve().with_name("reply_poller.py")
            if sibling.is_file():
                spec = importlib.util.spec_from_file_location(
                    "_x_sidecar_reply_poller", sibling
                )
                if spec is not None and spec.loader is not None:
                    loaded = importlib.util.module_from_spec(spec)
                    sys.modules[spec.name] = loaded
                    spec.loader.exec_module(loaded)
                    mod = loaded
    fn = getattr(mod, "poll_account_replies", None) if mod is not None else None
    return fn if callable(fn) else None


def _resolve_int_env(name: str, default: int, *, minimum: int = 1, maximum: int = 12) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def create_app(
    *,
    pool: MaritimeXBrowserPool | None = None,
    rate_limiter: AdaptiveRateLimiter | None = None,
    report_url: str | None = None,
    report_fn: Callable[[str | None, str | None, Mapping[str, Any]], Awaitable[bool]] | None = None,
) -> FastAPI:
    browser_pool = pool or MaritimeXBrowserPool(
        profiles_root=Path(os.environ.get("X_BROWSER_PROFILES_DIR") or DEFAULT_PROFILES_DIR),
        base_url=os.environ.get("X_BASE_URL") or DEFAULT_X_BASE_URL,
    )
    max_conc = _resolve_int_env("X_SIDECAR_MAX_CONCURRENCY", 6, minimum=1, maximum=12)
    init_conc = _resolve_int_env(
        "X_SIDECAR_INITIAL_CONCURRENCY", min(3, max_conc), minimum=1, maximum=max_conc
    )
    per_acc_conc = _resolve_int_env(
        "X_SIDECAR_PER_ACCOUNT_CONCURRENCY", 1, minimum=1, maximum=max_conc
    )
    limiter = rate_limiter or AdaptiveRateLimiter(
        initial_concurrency=init_conc,
        min_concurrency=1,
        max_concurrency=max_conc,
        per_account_concurrency=per_acc_conc,
    )
    callback_sender = report_fn or post_crmtg_report

    def _resolve_report_url() -> str:
        if report_url is not None:
            return report_url.strip()
        return (os.environ.get("CRMTG_REPORT_URL") or "").strip()

    def _resolve_report_token() -> str:
        return (
            os.environ.get("CRMTG_REPORT_TOKEN")
            or os.environ.get("X_SIDECAR_TOKEN")
            or ""
        ).strip()

    def _validate_request_account_id(raw_account_id: str) -> str:
        clean_id = validate_account_id(raw_account_id)
        profiles_root = getattr(browser_pool, "profiles_root", None)
        if isinstance(profiles_root, Path):
            resolve_account_profile_dir(profiles_root, clean_id)
        return clean_id

    def _redact(
        value: Any,
        *,
        proxy_url: str | None = None,
        extra_secrets: tuple[str, ...] = (),
    ) -> str:
        secrets = (*extract_proxy_secrets(proxy_url), *extra_secrets)
        return redact_secrets(str(value), extra_secrets=secrets)

    async def _emit_report(payload: dict[str, Any]) -> bool:
        target_url = _resolve_report_url()
        if not target_url:
            return False
        token = _resolve_report_token()
        try:
            target_url = validate_report_url(target_url)
        except ValueError as exc:
            logger.warning(
                "Skipping crmtg report dispatch: %s url=%s",
                redact_secrets(str(exc), extra_secrets=(token,)),
                redact_secrets(target_url, extra_secrets=(token,)),
            )
            return False
        try:
            return bool(await callback_sender(target_url, token, payload))
        except Exception as exc:
            logger.warning(
                "crmtg report dispatch failed url=%s err=%s",
                redact_secrets(target_url, extra_secrets=(token,)),
                redact_secrets(str(exc), extra_secrets=(token,)),
            )
            return False

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if pool is None and hasattr(browser_pool, "start_maintenance_loop"):
            try:
                interval = float(os.environ.get("X_SIDECAR_MAINT_INTERVAL_SEC") or "60")
            except ValueError:
                interval = 60.0
            browser_pool.start_maintenance_loop(interval_sec=max(1.0, interval))
        try:
            yield
        finally:
            if pool is None:
                await browser_pool.close()

    app = FastAPI(title="SoftUGC Maritime X Sidecar", version="1.1.0", lifespan=lifespan)
    app.state.pool = browser_pool
    app.state.rate_limiter = limiter

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "service": "softugc-x-sidecar"}

    @app.get("/health")
    def health() -> dict[str, Any]:
        display = os.environ.get("DISPLAY") or ":99"
        rss_bytes = read_process_tree_rss_bytes()
        rss_mb = round(rss_bytes / (1024 * 1024), 1) if rss_bytes is not None else 0.0
        return {
            "ok": True,
            "service": "softugc-x-sidecar",
            "display": display,
            "profiles_dir": str(getattr(browser_pool, "profiles_root", DEFAULT_PROFILES_DIR)),
            "accounts": browser_pool.account_statuses(),
            "rss_mb": rss_mb,
            "last_soft_restart_utc": getattr(browser_pool, "last_soft_restart_utc", None),
            "rate_limit": limiter.snapshot().model_dump(mode="json"),
            "account_rate_limits": {
                acc: snap.model_dump(mode="json")
                for acc, snap in limiter.all_snapshots().items()
            },
            "report_callback_configured": bool(_resolve_report_url()),
        }

    @app.post("/v1/accounts/{account_id}/open-login", dependencies=[Depends(_require_bearer_token)])
    async def open_login(account_id: str, body: OpenLoginIn | None = None) -> dict[str, Any]:
        raw_proxy = body.proxy_url if body else None
        try:
            clean_account_id = _validate_request_account_id(account_id)
            parse_proxy_settings(raw_proxy)
            return await browser_pool.open_login_for_novnc(
                clean_account_id,
                proxy_url=raw_proxy,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=_redact(exc, proxy_url=raw_proxy)
            ) from exc
        except BrowserUnavailableError as exc:
            raise HTTPException(
                status_code=503, detail=_redact(exc, proxy_url=raw_proxy)
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=_redact(exc, proxy_url=raw_proxy)
            ) from exc

    @app.post("/v1/dm/send", dependencies=[Depends(_require_bearer_token)])
    async def send_dm(body: SendDMIn) -> dict[str, Any]:
        if _LEGACY_BRAND_RE.search(body.dm_text):
            raise HTTPException(
                status_code=400,
                detail="Sacred Rule 1 violation: legacy brand forbidden in X DM",
            )
        try:
            clean_account_id = _validate_request_account_id(body.account_id)
            parse_proxy_settings(body.proxy_url)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=_redact(exc, proxy_url=body.proxy_url)
            ) from exc
        clean_handle = body.x_handle.strip().lstrip("@")
        try:
            async with limiter.slot(clean_account_id):
                res = await browser_pool.send_dm(
                    account_id=clean_account_id,
                    x_handle=body.x_handle,
                    dm_text=body.dm_text,
                    proxy_url=body.proxy_url,
                    like_latest_post=bool(body.pre_warm.enabled and body.pre_warm.like_latest_post),
                )
            await limiter.on_success(clean_account_id)
            resolved_handle = str(res.get("x_handle") or clean_handle)
            message_id = str(
                res.get("message_id")
                or f"xsidecar:{resolved_handle}:{int(time.time() * 1000)}"
            )
            res["message_id"] = message_id
            await _emit_report(
                {
                    "event": "sent",
                    "account_id": clean_account_id,
                    "x_handle": resolved_handle,
                    "lead_id": body.lead_id,
                    "dm_text": body.dm_text,
                    "message_id": message_id,
                    "pre_warm_liked": bool(res.get("pre_warm_liked", False)),
                }
            )
            return res
        except ChallengeBlockedError as exc:
            safe_detail = _redact(exc, proxy_url=body.proxy_url)
            await _emit_report(
                {
                    "event": "challenge_blocked",
                    "account_id": clean_account_id,
                    "x_handle": clean_handle,
                    "lead_id": body.lead_id,
                    "detail": safe_detail,
                }
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error_kind": "challenge_blocked",
                    "session_status": "challenge_blocked",
                    "detail": safe_detail,
                },
            ) from exc
        except SessionExpiredError as exc:
            safe_detail = _redact(exc, proxy_url=body.proxy_url)
            await _emit_report(
                {
                    "event": "session_expired",
                    "account_id": clean_account_id,
                    "x_handle": clean_handle,
                    "lead_id": body.lead_id,
                    "detail": safe_detail,
                }
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error_kind": "session_expired",
                    "session_status": "session_expired",
                    "detail": safe_detail,
                },
            ) from exc
        except RateLimitedError as exc:
            delay = await limiter.on_rate_limited(
                clean_account_id, retry_after_sec=exc.retry_after_sec
            )
            raise HTTPException(
                status_code=429,
                detail={
                    "error_kind": "rate_limited",
                    "account_id": clean_account_id,
                    "retry_after_sec": round(delay, 3),
                    "detail": _redact(exc, proxy_url=body.proxy_url),
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=_redact(exc, proxy_url=body.proxy_url)
            ) from exc
        except BrowserUnavailableError as exc:
            raise HTTPException(
                status_code=503, detail=_redact(exc, proxy_url=body.proxy_url)
            ) from exc
        except Exception as exc:
            safe_detail = _redact(exc, proxy_url=body.proxy_url)
            if is_rate_limit_signal(safe_detail):
                delay = await limiter.on_rate_limited(clean_account_id)
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error_kind": "rate_limited",
                        "account_id": clean_account_id,
                        "retry_after_sec": round(delay, 3),
                        "detail": safe_detail,
                    },
                ) from exc
            raise HTTPException(status_code=502, detail=safe_detail) from exc

    @app.post("/v1/dm/poll-replies", dependencies=[Depends(_require_bearer_token)])
    async def poll_replies(body: PollRepliesIn) -> dict[str, Any]:
        poll_fn = _load_reply_poller()
        if poll_fn is None:
            raise HTTPException(
                status_code=501,
                detail="app.reply_poller.poll_account_replies is not installed yet",
            )
        try:
            clean_account_id = _validate_request_account_id(body.account_id)
            parse_proxy_settings(body.proxy_url)
            effective_report_url = resolve_allowed_report_url(
                body.report_url, _resolve_report_url()
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=_redact(exc, proxy_url=body.proxy_url)
            ) from exc
        effective_token = _resolve_report_token() or None
        handles_set = (
            {h.strip().lstrip("@").lower() for h in body.known_handles if h and h.strip()}
            if body.known_handles is not None
            else None
        )
        try:
            async with limiter.slot(clean_account_id):
                res = await poll_fn(
                    browser_pool,
                    clean_account_id,
                    known_handles=handles_set,
                    report_url=effective_report_url,
                    api_token=effective_token,
                    timeout_ms=body.timeout_ms,
                    proxy_url=body.proxy_url,
                )
            await limiter.on_success(clean_account_id)
            return res
        except ChallengeBlockedError as exc:
            safe_detail = _redact(exc, proxy_url=body.proxy_url)
            await _emit_report(
                {
                    "event": "challenge_blocked",
                    "account_id": clean_account_id,
                    "detail": safe_detail,
                }
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error_kind": "challenge_blocked",
                    "session_status": "challenge_blocked",
                    "detail": safe_detail,
                },
            ) from exc
        except SessionExpiredError as exc:
            safe_detail = _redact(exc, proxy_url=body.proxy_url)
            await _emit_report(
                {
                    "event": "session_expired",
                    "account_id": clean_account_id,
                    "detail": safe_detail,
                }
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "error_kind": "session_expired",
                    "session_status": "session_expired",
                    "detail": safe_detail,
                },
            ) from exc
        except RateLimitedError as exc:
            delay = await limiter.on_rate_limited(
                clean_account_id, retry_after_sec=exc.retry_after_sec
            )
            raise HTTPException(
                status_code=429,
                detail={
                    "error_kind": "rate_limited",
                    "account_id": clean_account_id,
                    "retry_after_sec": round(delay, 3),
                    "detail": _redact(exc, proxy_url=body.proxy_url),
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=_redact(exc, proxy_url=body.proxy_url)
            ) from exc
        except BrowserUnavailableError as exc:
            raise HTTPException(
                status_code=503, detail=_redact(exc, proxy_url=body.proxy_url)
            ) from exc
        except Exception as exc:
            safe_detail = _redact(exc, proxy_url=body.proxy_url)
            if is_rate_limit_signal(safe_detail):
                delay = await limiter.on_rate_limited(clean_account_id)
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error_kind": "rate_limited",
                        "account_id": clean_account_id,
                        "retry_after_sec": round(delay, 3),
                        "detail": safe_detail,
                    },
                ) from exc
            raise HTTPException(status_code=502, detail=safe_detail) from exc

    @app.post("/v1/browser/restart", dependencies=[Depends(_require_bearer_token)])
    async def restart_browser(body: RestartIn | None = None) -> dict[str, Any]:
        clean_account_id: str | None = None
        try:
            if body is not None and body.account_id is not None:
                clean_account_id = _validate_request_account_id(body.account_id)
            return await browser_pool.restart_account(clean_account_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_redact(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_redact(exc)) from exc

    return app
