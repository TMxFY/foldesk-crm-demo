"""Unit tests for Maritime x-sidecar inbound X DM reply poller (Global Reply-Stop trigger)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR_APP_DIR = REPO_ROOT / "deploy" / "x-sidecar" / "app"


def _load_sidecar_modules() -> tuple[types.ModuleType, types.ModuleType]:
    """Load deploy/x-sidecar/app/{browser,reply_poller}.py without colliding with crmtg's app package."""
    pkg_name = "_x_sidecar_reply_poller_pkg"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(SIDECAR_APP_DIR)]
        sys.modules[pkg_name] = pkg

    def _load(sub: str) -> types.ModuleType:
        full_name = f"{pkg_name}.{sub}"
        if full_name in sys.modules:
            return sys.modules[full_name]
        spec = importlib.util.spec_from_file_location(
            full_name,
            SIDECAR_APP_DIR / f"{sub}.py",
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)
        return mod

    browser_mod = _load("browser")
    poller_mod = _load("reply_poller")
    return browser_mod, poller_mod


browser_mod, poller_mod = _load_sidecar_modules()


class _FakeLocator:
    def __init__(self, *, text: str = "", wait_ok: bool = True) -> None:
        self._text = text
        self._wait_ok = wait_ok
        self.first = self

    async def inner_text(self, timeout: int | None = None) -> str:
        return self._text

    async def wait_for(self, state: str = "visible", timeout: int | None = None) -> None:
        if not self._wait_ok:
            raise TimeoutError("conversation row not visible")


class _FakePage:
    def __init__(
        self,
        *,
        final_url: str = "https://x.com/messages",
        title: str = "Messages / X",
        body_text: str = "Messages",
        raw_threads: list[dict[str, Any]] | None = None,
    ) -> None:
        self._final_url = final_url
        self.url = "about:blank"
        self._title = title
        self._body_text = body_text
        self._raw_threads = list(raw_threads or [])
        self.visited_urls: list[str] = []
        self.default_timeout: int | None = None
        self.evaluate_calls = 0

    def set_default_timeout(self, timeout_ms: int) -> None:
        self.default_timeout = timeout_ms

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.visited_urls.append(url)
        self.url = self._final_url

    async def wait_for_timeout(self, timeout_ms: int) -> None:
        return None

    async def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _FakeLocator:
        if selector == "body":
            return _FakeLocator(text=self._body_text)
        return _FakeLocator(wait_ok=bool(self._raw_threads))

    async def evaluate(self, script: str) -> list[dict[str, Any]]:
        self.evaluate_calls += 1
        assert "conversation" in script
        return list(self._raw_threads)


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self.pages = [page]

    async def new_page(self) -> _FakePage:
        return self.pages[0]


class _FakePool:
    def __init__(self, page: _FakePage, *, base_url: str = "https://x.com") -> None:
        self.base_url = base_url
        self._page = page
        self._ctx = _FakeContext(page)
        self._locks: dict[str, asyncio.Lock] = {}
        self._statuses: dict[str, str] = {}
        self.ensured_accounts: list[tuple[str, str | None]] = []

    def _lock_for(self, account_id: str) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[account_id] = lock
        return lock

    async def _ensure_context(self, account_id: str, proxy_url: str | None = None) -> _FakeContext:
        self.ensured_accounts.append((account_id, proxy_url))
        return self._ctx


def test_parse_inbound_dm_threads_filters_empty_self_invalid_and_trims_snippet() -> None:
    long_msg = "Interested in SoftUGC! " + ("x" * 350)
    raw = [
        None,  # malformed non-mapping
        {"x_handle": "", "snippet": "empty handle"},
        {"x_handle": "invalid handle!", "snippet": "bad chars"},
        {"x_handle": "way_too_long_handle_1234", "snippet": "over 15 chars"},
        {"x_handle": "@empty_snip", "snippet": "   \n\t  "},
        {"x_handle": "@self_prefix", "snippet": "You: Hey, following up on my DM"},
        {"x_handle": "@self_sent", "snippet": "You sent a GIF"},
        {"x_handle": "@self_ru", "snippet": "Вы: Привет!"},
        {"x_handle": "@self_flag", "snippet": "Sure", "is_self": True},
        {"x_handle": "@outbound_dir", "snippet": "Sure", "direction": "outbound"},
        {"x_handle": "@not_inbound", "snippet": "Sure", "is_inbound": False},
        {"x_handle": "@sender_self", "snippet": "Sure", "sender": "self"},
        {"x_handle": "@our_own_acc", "snippet": "Note to self"},
        {
            "x_handle": " @Founder_Alice ",
            "snippet": f"  {long_msg}  ",
            "unread": True,
            "timestamp": "2026-11-30T20:00:00Z",
        },
        {
            "handle": "YouTube_Fan",
            "last_message": "Your product looks\n\nawesome!   YouTube link?",
            "unread": False,
        },
    ]

    parsed = poller_mod.parse_inbound_dm_threads(raw, self_handle="@our_own_acc")
    assert [row["x_handle"] for row in parsed] == ["Founder_Alice", "YouTube_Fan"]

    alice = parsed[0]
    assert len(alice["snippet"]) <= 280
    assert alice["snippet"].startswith("Interested in SoftUGC!")
    assert alice["unread"] is True
    assert alice["timestamp"] == "2026-11-30T20:00:00Z"

    yt_fan = parsed[1]
    assert yt_fan["snippet"] == "Your product looks awesome! YouTube link?"
    assert yt_fan["unread"] is False

    # Pure & deterministic: repeating produces identical output
    assert poller_mod.parse_inbound_dm_threads(raw, self_handle="@our_own_acc") == parsed


def test_parse_inbound_dm_threads_dedupes_case_insensitively() -> None:
    raw = [
        {"x_handle": "@Alice_Dev", "snippet": "You: skipped outbound first"},
        {"x_handle": "@Alice_Dev", "snippet": "First valid reply", "unread": True},
        {"x_handle": "alice_dev", "snippet": "Duplicate lowercase reply", "unread": False},
        {"x_handle": "ALICE_DEV", "snippet": "Duplicate uppercase reply", "unread": True},
        {"x_handle": "@bob_ceo", "snippet": "Count me in", "unread": True},
    ]
    parsed = poller_mod.parse_inbound_dm_threads(raw)
    assert parsed == [
        {"x_handle": "Alice_Dev", "snippet": "First valid reply", "unread": True},
        {"x_handle": "bob_ceo", "snippet": "Count me in", "unread": True},
    ]


def test_parse_inbound_dm_threads_known_handles_allowlist() -> None:
    raw = [
        {"x_handle": "@Alice_Dev", "snippet": "Yes let's talk", "unread": True},
        {"x_handle": "@random_spammer", "snippet": "Buy crypto", "unread": True},
        {"x_handle": "Bob_Growth", "snippet": "Send pricing", "unread": False},
    ]

    # Case-insensitive & '@' tolerant allowlist
    filtered = poller_mod.parse_inbound_dm_threads(
        raw,
        known_handles={"alice_dev", "@BOB_GROWTH"},
    )
    assert [r["x_handle"] for r in filtered] == ["Alice_Dev", "Bob_Growth"]

    # Explicit empty known_handles set is fail-closed -> returns []
    assert poller_mod.parse_inbound_dm_threads(raw, known_handles=set()) == []


def test_poll_account_replies_dispatches_report_callbacks_and_releases_lock() -> None:
    page = _FakePage(
        raw_threads=[
            {"x_handle": "@Lead_One", "snippet": "Sounds good, send a deck!", "unread": True},
            {"x_handle": "lead_one", "snippet": "Duplicate row", "unread": True},
            {"x_handle": "@Lead_Two", "snippet": "You: Hey following up", "unread": False},
            {"x_handle": "@Stranger_X", "snippet": "Unrelated DM", "unread": True},
            {"x_handle": "@Lead_Three", "snippet": "Let's jump on a call tomorrow", "unread": False},
        ]
    )
    pool = _FakePool(page)
    posted: list[tuple[str, dict[str, Any], dict[str, str], bool]] = []

    async def fake_post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        # Browser lock must already be released before external HTTP callback
        lock_held = pool._lock_for("x_blue_1").locked()
        posted.append((url, payload, headers, lock_held))
        return {"ok": True}

    res = asyncio.run(
        poller_mod.poll_account_replies(
            pool,
            "x_blue_1",
            known_handles={"lead_one", "@Lead_Two", "lead_three"},
            report_url="https://crm.softugc.com/api/x-dm/report",
            api_token="tok_super_secret_123",
            http_post_fn=fake_post,
            timeout_ms=18000,
        )
    )

    assert page.visited_urls == ["https://x.com/messages"]
    assert page.default_timeout == 18000
    assert pool._statuses["x_blue_1"] == "authenticated"
    assert res["ok"] is True
    assert res["account_id"] == "x_blue_1"
    assert res["session_status"] == "authenticated"
    assert res["replies_found"] == 2
    assert res["reported"] == ["Lead_One", "Lead_Three"]
    assert res["reported_count"] == 2
    assert res["report_errors"] == []

    assert len(posted) == 2
    assert posted[0][0] == "https://crm.softugc.com/api/x-dm/report"
    assert posted[0][1] == {
        "event": "replied",
        "account_id": "x_blue_1",
        "x_handle": "Lead_One",
        "snippet": "Sounds good, send a deck!",
    }
    assert posted[0][2]["Authorization"] == "Bearer tok_super_secret_123"
    assert posted[0][3] is False  # lock released prior to callback

    assert posted[1][1] == {
        "event": "replied",
        "account_id": "x_blue_1",
        "x_handle": "Lead_Three",
        "snippet": "Let's jump on a call tomorrow",
    }

    # Verify zero collision with crmtg's app package & 100% auth compatibility with POST /api/x-dm/report
    from app.x_dm_worker import verify_x_sidecar_report_auth

    raw_body = json.dumps(posted[0][1]).encode("utf-8")
    ok_auth, status_code, reason = verify_x_sidecar_report_auth(
        raw_body,
        authorization=posted[0][2]["Authorization"],
        expected_token="tok_super_secret_123",
    )
    assert (ok_auth, status_code, reason) == (True, 200, "bearer_ok")


def test_poll_account_replies_without_report_url_skips_http_dispatch() -> None:
    page = _FakePage(
        raw_threads=[{"x_handle": "@founder_ok", "snippet": "Interested!", "unread": True}]
    )
    pool = _FakePool(page)
    called = False

    def should_not_be_called(*args: Any, **kwargs: Any) -> None:
        nonlocal called
        called = True

    res = asyncio.run(
        poller_mod.poll_account_replies(
            pool,
            "x_blue_2",
            report_url=None,
            http_post_fn=should_not_be_called,
        )
    )

    assert called is False
    assert res["ok"] is True
    assert res["replies_found"] == 1
    assert res["reported"] == []
    assert res["reported_count"] == 0
    assert res["report_errors"] == []


def test_poll_account_replies_default_httpx_async_client_and_sync_4arg_fn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _FakePage(
        raw_threads=[{"x_handle": "@httpx_lead", "snippet": "Ping me details", "unread": True}]
    )
    pool = _FakePool(page)
    captured_requests: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (
                str(request.url),
                request.headers.get("authorization", ""),
                json.loads(request.content.decode("utf-8")),
            )
        )
        return httpx.Response(200, json={"ok": True})

    real_async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        poller_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=transport, **kwargs),
    )

    res = asyncio.run(
        poller_mod.poll_account_replies(
            pool,
            "x_blue_3",
            report_url="https://crm.softugc.com/api/x-dm/report",
            api_token="httpx_secret_tok",
        )
    )

    assert res["reported"] == ["httpx_lead"]
    assert res["report_errors"] == []
    assert captured_requests == [
        (
            "https://crm.softugc.com/api/x-dm/report",
            "Bearer httpx_secret_tok",
            {
                "event": "replied",
                "account_id": "x_blue_3",
                "x_handle": "httpx_lead",
                "snippet": "Ping me details",
            },
        )
    ]

    # Also verify sync 4-arg http_post_fn(url, payload, headers, timeout) support
    sync_calls: list[float] = []

    def sync_post_4arg(
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        sync_calls.append(timeout)
        return {"ok": True}

    res2 = asyncio.run(
        poller_mod.poll_account_replies(
            pool,
            "x_blue_3",
            report_url="https://crm.softugc.com/api/x-dm/report",
            api_token="httpx_secret_tok",
            http_post_fn=sync_post_4arg,
            timeout_ms=12000,
        )
    )
    assert res2["reported"] == ["httpx_lead"]
    assert sync_calls == [12.0]


def test_poll_account_replies_partial_callback_error_continues_and_redacts_token() -> None:
    page = _FakePage(
        raw_threads=[
            {"x_handle": "@lead_fail", "snippet": "First reply", "unread": True},
            {"x_handle": "@lead_ok", "snippet": "Second reply", "unread": True},
        ]
    )
    pool = _FakePool(page)
    secret_token = "ultra_secret_bearer_token_999"

    async def flaky_post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        if payload["x_handle"] == "lead_fail":
            raise RuntimeError(f"HTTP 502 with Bearer {secret_token} and token={secret_token}")
        return {"ok": True}

    res = asyncio.run(
        poller_mod.poll_account_replies(
            pool,
            "x_blue_1",
            report_url="https://crm.softugc.com/api/x-dm/report",
            api_token=secret_token,
            http_post_fn=flaky_post,
        )
    )

    assert res["replies_found"] == 2
    assert res["reported"] == ["lead_ok"]
    assert res["reported_count"] == 1
    assert len(res["report_errors"]) == 1
    assert res["report_errors"][0]["x_handle"] == "lead_fail"
    assert secret_token not in res["report_errors"][0]["error"]
    assert "[redacted]" in res["report_errors"][0]["error"]


@pytest.mark.parametrize(
    "redirect_url",
    [
        "https://x.com/i/flow/login?redirect_after_login=%2Fmessages",
        "https://x.com/login",
        "https://x.com/account/access",
    ],
)
def test_poll_account_replies_fail_closed_on_login_redirect(redirect_url: str) -> None:
    page = _FakePage(
        final_url=redirect_url,
        title="Log in to X / X",
        body_text="Sign in to X",
        raw_threads=[{"x_handle": "@should_not_scrape", "snippet": "Hi", "unread": True}],
    )
    pool = _FakePool(page)
    callback_called = False

    async def spy_post(*args: Any, **kwargs: Any) -> None:
        nonlocal callback_called
        callback_called = True

    with pytest.raises(browser_mod.SessionExpiredError):
        asyncio.run(
            poller_mod.poll_account_replies(
                pool,
                "x_blue_expired",
                report_url="https://crm.softugc.com/api/x-dm/report",
                api_token="tok_123",
                http_post_fn=spy_post,
            )
        )

    assert pool._statuses["x_blue_expired"] == "session_expired"
    assert page.evaluate_calls == 0
    assert callback_called is False


@pytest.mark.parametrize(
    ("title", "body_text", "final_url"),
    [
        ("Just a moment...", "Checking your browser cf-turnstile", "https://x.com/messages"),
        ("Attention Required!", "Cloudflare cf-challenge", "https://x.com/messages"),
        ("Authenticate your account", "Arkose FunCaptcha challenge", "https://x.com/account/login_challenge"),
        ("Messages / X", "Please verify your identity to continue", "https://x.com/messages"),
    ],
)
def test_poll_account_replies_fail_closed_on_challenge_zero_bypass(
    title: str,
    body_text: str,
    final_url: str,
) -> None:
    page = _FakePage(
        final_url=final_url,
        title=title,
        body_text=body_text,
        raw_threads=[{"x_handle": "@should_not_scrape", "snippet": "Hi", "unread": True}],
    )
    pool = _FakePool(page)
    callback_called = False

    async def spy_post(*args: Any, **kwargs: Any) -> None:
        nonlocal callback_called
        callback_called = True

    with pytest.raises(browser_mod.ChallengeBlockedError) as exc_info:
        asyncio.run(
            poller_mod.poll_account_replies(
                pool,
                "x_blue_challenged",
                report_url="https://crm.softugc.com/api/x-dm/report",
                api_token="tok_123",
                http_post_fn=spy_post,
            )
        )

    assert isinstance(exc_info.value, browser_mod.SessionExpiredError)
    assert pool._statuses["x_blue_challenged"] == "challenge_blocked"
    assert page.evaluate_calls == 0
    assert callback_called is False


def test_poll_account_replies_validates_account_id_and_report_url() -> None:
    page = _FakePage()
    pool = _FakePool(page)

    with pytest.raises(ValueError, match="account_id"):
        asyncio.run(poller_mod.poll_account_replies(pool, "../escape"))

    with pytest.raises(ValueError, match="report_url"):
        asyncio.run(
            poller_mod.poll_account_replies(
                pool,
                "x_blue_1",
                report_url="file:///etc/passwd",
            )
        )


@pytest.mark.parametrize(
    ("title", "body_text"),
    [
        ("Rate limit exceeded / X", "Please wait a few moments"),
        ("Messages / X", "Too many requests — try again later"),
        ("X", "Something went wrong. Try reloading."),
    ],
)
def test_poll_account_replies_raises_rate_limited_on_rate_limit_page(
    title: str,
    body_text: str,
) -> None:
    page = _FakePage(
        final_url="https://x.com/messages",
        title=title,
        body_text=body_text,
        raw_threads=[{"x_handle": "@should_not_scrape", "snippet": "Hi", "unread": True}],
    )
    pool = _FakePool(page)
    callback_called = False

    async def spy_post(*args: Any, **kwargs: Any) -> None:
        nonlocal callback_called
        callback_called = True

    with pytest.raises(browser_mod.RateLimitedError):
        asyncio.run(
            poller_mod.poll_account_replies(
                pool,
                "x_blue_rl",
                report_url="https://crm.softugc.com/api/x-dm/report",
                api_token="tok_123",
                http_post_fn=spy_post,
            )
        )

    assert "x_blue_rl" not in pool._statuses
    assert page.evaluate_calls == 0
    assert callback_called is False


@pytest.mark.parametrize(
    "blocked_report_url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://169.254.10.20/api/x-dm/report",
        "http://[fe80::1]/api/x-dm/report",
        "http://[::ffff:169.254.169.254]/api/x-dm/report",
        "http://0.0.0.0:18084/api/x-dm/report",
        "http://[::]:18084/api/x-dm/report",
        "http://metadata.google.internal/computeMetadata/v1/",
    ],
)
def test_poll_account_replies_blocks_ssrf_metadata_and_unspecified_report_urls(
    blocked_report_url: str,
) -> None:
    page = _FakePage(
        raw_threads=[{"x_handle": "@lead_1", "snippet": "Interested", "unread": True}]
    )
    pool = _FakePool(page)

    with pytest.raises(ValueError, match="report_url"):
        asyncio.run(
            poller_mod.poll_account_replies(
                pool,
                "x_blue_1",
                report_url=blocked_report_url,
                api_token="tok_secret",
            )
        )
    assert pool.ensured_accounts == []


def test_poll_account_replies_forwards_proxy_url_and_strips_account_id() -> None:
    page = _FakePage(raw_threads=[])
    pool = _FakePool(page)
    proxy = "http://nm_u:nm_pw@gate.nodemaven.com:8080"

    res = asyncio.run(
        poller_mod.poll_account_replies(
            pool,
            "  x_blue_proxy  ",
            proxy_url=proxy,
        )
    )
    assert res["ok"] is True
    assert res["account_id"] == "x_blue_proxy"
    assert pool.ensured_accounts == [("x_blue_proxy", proxy)]


def test_reply_poller_source_has_zero_captcha_bypass_or_headless_override() -> None:
    src = (SIDECAR_APP_DIR / "reply_poller.py").read_text(encoding="utf-8").lower()
    for forbidden in ("2captcha", "anticaptcha", "capsolver", "playwright_stealth", "headless=true"):
        assert forbidden not in src
