"""FastAPI HTTP server for Maritime X Outreach Sidecar (Xvfb + noVNC + per-account Chromium)."""

from __future__ import annotations

import hmac
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from app.browser import (
    BrowserUnavailableError,
    ChallengeBlockedError,
    DEFAULT_PROFILES_DIR,
    DEFAULT_X_BASE_URL,
    MaritimeXBrowserPool,
    SessionExpiredError,
    redact_secrets,
)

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
    pre_warm: PreWarmIn = Field(default_factory=PreWarmIn)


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


def create_app(*, pool: MaritimeXBrowserPool | None = None) -> FastAPI:
    browser_pool = pool or MaritimeXBrowserPool(
        profiles_root=Path(os.environ.get("X_BROWSER_PROFILES_DIR") or DEFAULT_PROFILES_DIR),
        base_url=os.environ.get("X_BASE_URL") or DEFAULT_X_BASE_URL,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            if pool is None:
                await browser_pool.close()

    app = FastAPI(title="SoftUGC Maritime X Sidecar", version="1.0.0", lifespan=lifespan)
    app.state.pool = browser_pool

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "service": "softugc-x-sidecar"}

    @app.get("/health")
    def health() -> dict[str, Any]:
        display = os.environ.get("DISPLAY") or ":99"
        return {
            "ok": True,
            "service": "softugc-x-sidecar",
            "display": display,
            "profiles_dir": str(browser_pool.profiles_root),
            "accounts": browser_pool.account_statuses(),
        }

    @app.post("/v1/accounts/{account_id}/open-login", dependencies=[Depends(_require_bearer_token)])
    async def open_login(account_id: str, body: OpenLoginIn | None = None) -> dict[str, Any]:
        try:
            return await browser_pool.open_login_for_novnc(
                account_id,
                proxy_url=body.proxy_url if body else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except BrowserUnavailableError as exc:
            raise HTTPException(status_code=503, detail=redact_secrets(str(exc))) from exc

    @app.post("/v1/dm/send", dependencies=[Depends(_require_bearer_token)])
    async def send_dm(body: SendDMIn) -> dict[str, Any]:
        if _LEGACY_BRAND_RE.search(body.dm_text):
            raise HTTPException(
                status_code=400,
                detail="Sacred Rule 1 violation: legacy brand forbidden in X DM",
            )
        try:
            res = await browser_pool.send_dm(
                account_id=body.account_id,
                x_handle=body.x_handle,
                dm_text=body.dm_text,
                proxy_url=body.proxy_url,
                like_latest_post=bool(body.pre_warm.enabled and body.pre_warm.like_latest_post),
            )
            res["message_id"] = f"xsidecar:{res['x_handle']}:{int(time.time() * 1000)}"
            return res
        except ChallengeBlockedError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error_kind": "challenge_blocked",
                    "session_status": "challenge_blocked",
                    "detail": redact_secrets(str(exc)),
                },
            ) from exc
        except SessionExpiredError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error_kind": "session_expired",
                    "session_status": "session_expired",
                    "detail": redact_secrets(str(exc)),
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except BrowserUnavailableError as exc:
            raise HTTPException(status_code=503, detail=redact_secrets(str(exc))) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=redact_secrets(str(exc))) from exc

    @app.post("/v1/browser/restart", dependencies=[Depends(_require_bearer_token)])
    async def restart_browser(body: RestartIn | None = None) -> dict[str, Any]:
        return await browser_pool.restart_account(body.account_id if body else None)

    return app
