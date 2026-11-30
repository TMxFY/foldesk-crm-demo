"""Standalone unit, FastAPI, and container security tests for deploy/x-sidecar/.

Loads deploy/x-sidecar/app/{browser,main}.py in a private module namespace so it
never collides with crmtg's top-level `app` package during full pytest runs.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from types import ModuleType
from typing import Any

from fastapi.testclient import TestClient
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SIDECAR_DIR = _REPO_ROOT / "deploy" / "x-sidecar"
_SIDECAR_APP_DIR = _SIDECAR_DIR / "app"
_MISSING = object()

_BROWSER_MOD_NAME = "_x_sidecar_isolated_browser"
_MAIN_MOD_NAME = "_x_sidecar_isolated_main"


def _load_x_sidecar_modules() -> tuple[ModuleType, ModuleType]:
    """Import deploy/x-sidecar/app/{browser,main}.py without polluting `sys.modules['app']`."""
    if _BROWSER_MOD_NAME in sys.modules and _MAIN_MOD_NAME in sys.modules:
        return sys.modules[_BROWSER_MOD_NAME], sys.modules[_MAIN_MOD_NAME]

    browser_spec = importlib.util.spec_from_file_location(
        _BROWSER_MOD_NAME,
        _SIDECAR_APP_DIR / "browser.py",
    )
    assert browser_spec is not None and browser_spec.loader is not None
    browser_mod = importlib.util.module_from_spec(browser_spec)
    sys.modules[_BROWSER_MOD_NAME] = browser_mod
    try:
        browser_spec.loader.exec_module(browser_mod)
    except Exception:
        sys.modules.pop(_BROWSER_MOD_NAME, None)
        raise

    main_spec = importlib.util.spec_from_file_location(
        _MAIN_MOD_NAME,
        _SIDECAR_APP_DIR / "main.py",
    )
    assert main_spec is not None and main_spec.loader is not None
    main_mod = importlib.util.module_from_spec(main_spec)

    # Save any existing crmtg `app` entries, bind a temporary shim strictly for
    # `from app.browser import ...` inside deploy/x-sidecar/app/main.py, and
    # restore sys.modules unconditionally in finally.
    prev_app = sys.modules.get("app", _MISSING)
    prev_app_browser = sys.modules.get("app.browser", _MISSING)
    prev_app_main = sys.modules.get("app.main", _MISSING)

    shim_pkg = ModuleType("app")
    shim_pkg.__path__ = [str(_SIDECAR_APP_DIR)]  # type: ignore[attr-defined]
    shim_pkg.browser = browser_mod  # type: ignore[attr-defined]

    try:
        sys.modules["app"] = shim_pkg
        sys.modules["app.browser"] = browser_mod
        sys.modules[_MAIN_MOD_NAME] = main_mod
        main_spec.loader.exec_module(main_mod)
    except Exception:
        sys.modules.pop(_MAIN_MOD_NAME, None)
        raise
    finally:
        if prev_app is _MISSING:
            sys.modules.pop("app", None)
        else:
            sys.modules["app"] = prev_app  # type: ignore[assignment]
        if prev_app_browser is _MISSING:
            sys.modules.pop("app.browser", None)
        else:
            sys.modules["app.browser"] = prev_app_browser  # type: ignore[assignment]
        if prev_app_main is _MISSING:
            sys.modules.pop("app.main", None)
        else:
            sys.modules["app.main"] = prev_app_main  # type: ignore[assignment]

    return browser_mod, main_mod


_BROWSER_MOD, _MAIN_MOD = _load_x_sidecar_modules()


# ---------------------------------------------------------------------------
# 0. Module Isolation Guard (Never Clashes With crmtg's Top-Level `app`)
# ---------------------------------------------------------------------------


def test_x_sidecar_import_does_not_pollute_crmtg_app_namespace():
    assert "app.browser" not in sys.modules
    assert str(_SIDECAR_DIR) not in sys.path

    crmtg_app = importlib.import_module("app")
    crmtg_app_file = getattr(crmtg_app, "__file__", None)
    assert crmtg_app_file is not None
    assert Path(crmtg_app_file).resolve().parent == (_REPO_ROOT / "app").resolve()

    crmtg_db = importlib.import_module("app.db")
    assert Path(crmtg_db.__file__).resolve().parent == (_REPO_ROOT / "app").resolve()

    # Sidecar main.py received the exact exception classes from sidecar browser.py
    assert _MAIN_MOD.SessionExpiredError is _BROWSER_MOD.SessionExpiredError
    assert _MAIN_MOD.ChallengeBlockedError is _BROWSER_MOD.ChallengeBlockedError
    assert _MAIN_MOD.BrowserUnavailableError is _BROWSER_MOD.BrowserUnavailableError


# ---------------------------------------------------------------------------
# 1. Profile Path Containment (`resolve_account_profile_dir`) & Handle Hygiene
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_id", "expected_name"),
    [
        ("x_blue_1", "x_blue_1"),
        ("acct-01", "acct-01"),
        ("A", "A"),
        ("  x_trimmed_2  ", "x_trimmed_2"),
        ("a" * 64, "a" * 64),
    ],
)
def test_resolve_account_profile_dir_valid_ids_contained_in_root(
    tmp_path: Path, raw_id: str, expected_name: str
):
    profiles_root = tmp_path / "profiles"
    profiles_root.mkdir()

    resolved = _BROWSER_MOD.resolve_account_profile_dir(profiles_root, raw_id)
    assert resolved == profiles_root.resolve() / expected_name
    assert resolved.is_relative_to(profiles_root.resolve())
    assert resolved != profiles_root.resolve()


@pytest.mark.parametrize(
    "bad_id",
    [
        "../escape",
        "..",
        ".",
        "/etc",
        "/etc/passwd",
        "a/b",
        "a\\b",
        "",
        "   ",
        "acct.with.dot",
        "acct with space",
        "a" * 65,
        "acct\x00evil",
    ],
)
def test_resolve_account_profile_dir_rejects_traversal_and_invalid_ids(
    tmp_path: Path, bad_id: str
):
    profiles_root = tmp_path / "profiles"
    profiles_root.mkdir()

    with pytest.raises(ValueError):
        _BROWSER_MOD.resolve_account_profile_dir(profiles_root, bad_id)


def test_resolve_account_profile_dir_blocks_symlink_escape(tmp_path: Path):
    profiles_root = tmp_path / "profiles"
    outside_dir = tmp_path / "outside"
    profiles_root.mkdir()
    outside_dir.mkdir()

    escape_link = profiles_root / "x_escape_link"
    escape_link.symlink_to(outside_dir)

    with pytest.raises(ValueError, match="escapes profiles root"):
        _BROWSER_MOD.resolve_account_profile_dir(profiles_root, "x_escape_link")


def test_validate_x_handle_accepts_valid_and_rejects_invalid():
    assert _BROWSER_MOD.validate_x_handle("founder_one") == "founder_one"
    assert _BROWSER_MOD.validate_x_handle("@SoftUGC_1") == "SoftUGC_1"
    assert _BROWSER_MOD.validate_x_handle("  @@growth_ceo  ") == "growth_ceo"

    for bad in ("", "   ", "@", "a" * 16, "bad-dash", "a/b", "https://x.com/founder"):
        with pytest.raises(ValueError, match="Invalid X handle"):
            _BROWSER_MOD.validate_x_handle(bad)


# ---------------------------------------------------------------------------
# 2. Proxy Settings Parser (`parse_proxy_settings`)
# ---------------------------------------------------------------------------


def test_parse_proxy_settings_valid_formats():
    assert _BROWSER_MOD.parse_proxy_settings(None) is None
    assert _BROWSER_MOD.parse_proxy_settings("") is None
    assert _BROWSER_MOD.parse_proxy_settings("   ") is None

    http_cfg = _BROWSER_MOD.parse_proxy_settings("http://nm_user:nm_pass@gate.nodemaven.com:8080")
    assert http_cfg == {
        "server": "http://gate.nodemaven.com:8080",
        "username": "nm_user",
        "password": "nm_pass",
    }
    assert "nm_pass" not in http_cfg["server"]

    # Percent-encoded username/password must be unquoted for Playwright auth
    encoded_cfg = _BROWSER_MOD.parse_proxy_settings(
        "http://user%40org:p%40ss%3A123%2Fabc@gate.nodemaven.com:8080"
    )
    assert encoded_cfg == {
        "server": "http://gate.nodemaven.com:8080",
        "username": "user@org",
        "password": "p@ss:123/abc",
    }

    https_cfg = _BROWSER_MOD.parse_proxy_settings("https://u1:p1@proxy.example.com:8443")
    assert https_cfg == {
        "server": "https://proxy.example.com:8443",
        "username": "u1",
        "password": "p1",
    }

    socks_cfg = _BROWSER_MOD.parse_proxy_settings("socks5://suser:spass@93.184.216.34:1080")
    assert socks_cfg == {
        "server": "socks5://93.184.216.34:1080",
        "username": "suser",
        "password": "spass",
    }

    socks5h_no_auth = _BROWSER_MOD.parse_proxy_settings("socks5h://45.33.32.156:1080")
    assert socks5h_no_auth == {"server": "socks5h://45.33.32.156:1080"}

    ipv6_pub = _BROWSER_MOD.parse_proxy_settings("socks5://[2606:4700:4700::1111]:1080")
    assert ipv6_pub == {"server": "socks5://[2606:4700:4700::1111]:1080"}

    four_part = _BROWSER_MOD.parse_proxy_settings("gate.nodemaven.com:8080:sticky_u:sticky_p")
    assert four_part == {
        "server": "http://gate.nodemaven.com:8080",
        "username": "sticky_u",
        "password": "sticky_p",
    }

    bare_host_port = _BROWSER_MOD.parse_proxy_settings("gate.nodemaven.com:8080")
    assert bare_host_port == {"server": "http://gate.nodemaven.com:8080"}


@pytest.mark.parametrize(
    "bad_proxy",
    [
        "file:///etc/passwd",
        "file://localhost/etc/passwd",
        "ftp://proxy.example.com:21",
        "http://",
        "socks5://:1080",
        "http://user:pass@",
        "://missing-scheme-host",
        "http://gate.nodemaven.com:99999",
        "http://gate.nodemaven.com:0",
    ],
)
def test_parse_proxy_settings_rejects_bad_scheme_or_missing_host(bad_proxy: str):
    with pytest.raises(ValueError):
        _BROWSER_MOD.parse_proxy_settings(bad_proxy)


@pytest.mark.parametrize(
    "ssrf_proxy",
    [
        "http://127.0.0.1:6080",
        "http://u:p@127.0.0.1:8821",
        "socks5://127.1:1080",
        "http://0177.0.0.1:8080",
        "http://2130706433:8080",
        "http://[::1]:8080",
        "http://[::ffff:127.0.0.1]:8080",
        "http://169.254.169.254:80",
        "http://[::ffff:169.254.169.254]:80",
        "http://[fe80::1]:8080",
        "http://10.0.0.1:8080",
        "http://172.16.0.5:8080",
        "http://192.168.1.1:8080",
        "http://100.64.0.1:8080",
        "http://[fc00::1]:8080",
        "http://[fd12::1]:8080",
        "http://0.0.0.0:8080",
        "http://[::]:8080",
        "http://224.0.0.1:8080",
        "http://localhost:8080",
        "http://sub.localhost:8080",
        "http://mybox.local:8080",
        "http://metadata.google.internal:80",
        "http://host.docker.internal:8080",
        "http://x-sidecar:8821",
        "127.0.0.1:6080:u:p",
        "169.254.169.254:80:u:p",
        "localhost:8821:u:p",
        "10.0.0.1:8080:u:p",
    ],
)
def test_parse_proxy_settings_blocks_ssrf_internal_loopback_private_and_local_hosts(
    ssrf_proxy: str,
):
    with pytest.raises(ValueError):
        _BROWSER_MOD.parse_proxy_settings(ssrf_proxy)


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://169.254.10.20/api/x-dm/report",
        "http://[fe80::1]/api/x-dm/report",
        "http://[::ffff:169.254.169.254]/latest/meta-data",
        "http://0.0.0.0:18084/api/x-dm/report",
        "http://[::]:18084/api/x-dm/report",
        "http://metadata.google.internal/computeMetadata/v1/",
        "https://user:pass@crm.softugc.com/api/x-dm/report",
    ],
)
def test_post_crmtg_report_blocks_link_local_metadata_and_unspecified_ips(blocked_url: str):
    calls: list[str] = []

    class _SpyClient:
        async def post(self, url: str, **kwargs: Any) -> Any:
            calls.append(url)
            return type("_Resp", (), {"status_code": 200, "text": "ok"})()

    ok = asyncio.run(
        _BROWSER_MOD.post_crmtg_report(
            blocked_url,
            "secret_tok_999",
            {"event": "sent", "account_id": "x_blue_1"},
            client=_SpyClient(),
        )
    )
    assert ok is False
    assert calls == []


def test_post_crmtg_report_allows_configured_public_and_loopback_urls():
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    class _SpyClient:
        async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> Any:
            calls.append((url, json, headers))
            return type("_Resp", (), {"status_code": 200, "text": "ok"})()

    for allowed_url in (
        "https://crm.softugc.com/api/x-dm/report",
        "http://127.0.0.1:18084/api/x-dm/report",
    ):
        ok = asyncio.run(
            _BROWSER_MOD.post_crmtg_report(
                allowed_url,
                "secret_tok_999",
                {"event": "sent", "account_id": "x_blue_1", "lead_id": 42},
                client=_SpyClient(),
            )
        )
        assert ok is True
    assert [c[0] for c in calls] == [
        "https://crm.softugc.com/api/x-dm/report",
        "http://127.0.0.1:18084/api/x-dm/report",
    ]


# ---------------------------------------------------------------------------
# 3. Headed Xvfb Launch Options (`build_launch_options`)
# ---------------------------------------------------------------------------


def test_build_launch_options_enforces_headed_xvfb_anti_detect_canon(tmp_path: Path):
    profile_dir = tmp_path / "x_blue_1"
    opts = _BROWSER_MOD.build_launch_options(profile_dir)

    assert opts["headless"] is False
    assert opts["no_viewport"] is True
    assert opts["user_data_dir"] == str(profile_dir)
    assert "--disable-blink-features=AutomationControlled" in opts["args"]
    assert "--enable-automation" in opts["ignore_default_args"]
    assert "proxy" not in opts

    proxy_cfg = {"server": "http://gate.nodemaven.com:8080", "username": "u", "password": "p"}
    opts_with_proxy = _BROWSER_MOD.build_launch_options(profile_dir, proxy=proxy_cfg)
    assert opts_with_proxy["headless"] is False
    assert opts_with_proxy["proxy"] == proxy_cfg
    assert opts_with_proxy["user_data_dir"] == str(profile_dir)


# ---------------------------------------------------------------------------
# 4. Login Redirect & Challenge Detection (Zero CAPTCHA Bypass)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x.com/i/flow/login", True),
        ("https://x.com/i/flow/login?redirect_after_login=%2Ffounder", True),
        ("https://x.com/I/Flow/Login", True),
        ("https://x.com/login", True),
        ("https://x.com/account/access", True),
        ("https://x.com/account/login_challenge?platform=web", True),
        ("https://x.com/founder_one", False),
        ("https://x.com/messages", False),
        ("https://x.com/home", False),
        ("", False),
    ],
)
def test_is_login_or_challenge_url(url: str, expected: bool):
    assert _BROWSER_MOD.is_login_or_challenge_url(url) is expected


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        ("Just a moment...", "", True),
        ("Attention Required! | Cloudflare", "", True),
        ("X", '<div class="cf-turnstile" data-sitekey="abc"></div>', True),
        ("X", "cf-challenge-running", True),
        ("Security check", "Arkose Labs enforcement challenge", True),
        ("Verify", "FunCaptcha puzzle required", True),
        ("X", "Please authenticate your account to continue", True),
        ("Verify your identity", "", True),
        ("X", "Confirm your email address", True),
        ("X", "Suspicious login prevented", True),
        ("Maya Chen (@maya) / X", "Building AI video tools at GlowLab", False),
        ("", "", False),
    ],
)
def test_is_challenge_page(title: str, body: str, expected: bool):
    assert _BROWSER_MOD.is_challenge_page(title, body) is expected


def test_sidecar_source_contains_zero_captcha_bypass_logic():
    forbidden_bypass_tokens = (
        "2captcha",
        "anticaptcha",
        "capsolver",
        "solve_captcha",
        "bypass_captcha",
        "turnstile_solve",
        "arkose_solve",
    )
    for py_name in ("browser.py", "main.py"):
        src = (_SIDECAR_APP_DIR / py_name).read_text(encoding="utf-8").casefold()
        for tok in forbidden_bypass_tokens:
            assert tok not in src, f"Forbidden CAPTCHA bypass reference '{tok}' found in {py_name}"


class _FakeLocator:
    def __init__(self, *, count: int = 0, text: str = "", events: list[str] | None = None, name: str = ""):
        self._count = count
        self._text = text
        self._events = events if events is not None else []
        self._name = name
        self.first = self

    async def count(self) -> int:
        return self._count

    async def inner_text(self, timeout: int = 3000) -> str:
        return self._text

    async def scroll_into_view_if_needed(self, timeout: int = 4000) -> None:
        self._events.append(f"scroll:{self._name}")

    async def wait_for(self, state: str = "visible", timeout: int = 30000) -> None:
        self._events.append(f"wait:{self._name}:{state}")

    async def fill(self, value: str) -> None:
        self._events.append(f"fill:{self._name}:{value}")

    async def click(self, timeout: int = 5000) -> None:
        self._events.append(f"click:{self._name}")


class _FakePage:
    def __init__(
        self,
        *,
        final_url: str,
        title: str = "Profile / X",
        body_text: str = "Founder profile",
        has_like: bool = True,
        has_dm: bool = True,
    ):
        self.url = ""
        self._final_url = final_url
        self._title = title
        self._body_text = body_text
        self._has_like = has_like
        self._has_dm = has_dm
        self.events: list[str] = []

    def set_default_timeout(self, timeout_ms: int) -> None:
        self.events.append(f"timeout:{timeout_ms}")

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.events.append(f"goto:{url}")
        self.url = self._final_url

    async def wait_for_timeout(self, ms: int) -> None:
        self.events.append(f"sleep:{ms}")

    async def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _FakeLocator:
        if selector == "body":
            return _FakeLocator(count=1, text=self._body_text, events=self.events, name="body")
        if selector == '[data-testid="like"]':
            return _FakeLocator(count=1 if self._has_like else 0, events=self.events, name="like")
        if selector == '[data-testid="sendDMFromProfile"]':
            return _FakeLocator(count=1 if self._has_dm else 0, events=self.events, name="dm_btn")
        if selector == '[data-testid="dmComposerTextInput"]':
            return _FakeLocator(count=1, events=self.events, name="composer")
        if selector == '[data-testid="dmComposerSendButton"]':
            return _FakeLocator(count=1, events=self.events, name="send_btn")
        return _FakeLocator(count=0, events=self.events, name=selector)


class _FakeContext:
    def __init__(self, page: _FakePage):
        self.pages = [page]
        self.closed = False

    async def new_page(self) -> _FakePage:
        return self.pages[0]

    async def close(self) -> None:
        self.closed = True


def test_browser_pool_stops_immediately_on_login_redirect_and_challenge(tmp_path: Path):
    pool = _BROWSER_MOD.MaritimeXBrowserPool(profiles_root=tmp_path)

    # 1) Redirected to /i/flow/login -> SessionExpiredError, zero clicks attempted
    login_page = _FakePage(final_url="https://x.com/i/flow/login?next=%2Ffounder_one")
    pool._contexts["x_blue_1"] = _FakeContext(login_page)
    with pytest.raises(_BROWSER_MOD.SessionExpiredError):
        asyncio.run(
            pool.send_dm(
                account_id="x_blue_1",
                x_handle="@founder_one",
                dm_text="Quick note from SoftUGC",
            )
        )
    assert pool.account_statuses()["x_blue_1"] == "session_expired"
    assert not any(ev.startswith("click:") for ev in login_page.events)

    # 2) Cloudflare Turnstile / Arkose page -> ChallengeBlockedError, zero bypass clicks
    challenge_page = _FakePage(
        final_url="https://x.com/founder_one",
        title="Just a moment...",
        body_text="Verify via cf-turnstile and Arkose Labs",
    )
    pool._contexts["x_blue_2"] = _FakeContext(challenge_page)
    with pytest.raises(_BROWSER_MOD.ChallengeBlockedError):
        asyncio.run(
            pool.send_dm(
                account_id="x_blue_2",
                x_handle="founder_one",
                dm_text="Quick note from SoftUGC",
            )
        )
    assert pool.account_statuses()["x_blue_2"] == "challenge_blocked"
    assert not any(ev.startswith("click:") for ev in challenge_page.events)


# ---------------------------------------------------------------------------
# 5. Secret Redaction (`redact_secrets`)
# ---------------------------------------------------------------------------


def test_redact_secrets_strips_bearer_proxy_creds_and_env_tokens(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("X_SIDECAR_TOKEN", "sidecar_super_secret_token_99")
    monkeypatch.setenv("X_NOVNC_PASSWORD", "novnc_secret_pw_77")
    monkeypatch.setenv("NODEMAVEN_PROXY_PASSWORD", "nm_env_pw_55")

    raw = (
        "Authorization: Bearer abcDEF123456_token.xyz | "
        "bearer lower_token_987654 | "
        "http://nm_user:nm_pass@gate.nodemaven.com:8080 | "
        "https://u2:p2@proxy.example.com:8443 | "
        "socks5://s_user:s_pass@198.51.100.10:1080 | "
        "socks5h://sh_user:sh_pass@198.51.100.11:1080 | "
        "raw=sidecar_super_secret_token_99 novnc=novnc_secret_pw_77 nm=nm_env_pw_55 extra=custom_secret_42"
    )
    cleaned = _BROWSER_MOD.redact_secrets(raw, extra_secrets=("custom_secret_42",))

    for secret in (
        "abcDEF123456_token.xyz",
        "lower_token_987654",
        "nm_user:nm_pass",
        "u2:p2",
        "s_user:s_pass",
        "sh_user:sh_pass",
        "sidecar_super_secret_token_99",
        "novnc_secret_pw_77",
        "nm_env_pw_55",
        "custom_secret_42",
    ):
        assert secret not in cleaned

    assert "Bearer [redacted]" in cleaned
    assert "http://[redacted]@gate.nodemaven.com:8080" in cleaned
    assert "https://[redacted]@proxy.example.com:8443" in cleaned
    assert "socks5://[redacted]@198.51.100.10:1080" in cleaned
    assert "socks5h://[redacted]@198.51.100.11:1080" in cleaned
    assert _BROWSER_MOD.redact_secrets("") == ""


# ---------------------------------------------------------------------------
# 6. FastAPI App Endpoints (`create_app(pool=FakePool())`)
# ---------------------------------------------------------------------------


class _FakePool:
    def __init__(self, profiles_root: Path):
        self.profiles_root = profiles_root
        self._statuses: dict[str, str] = {"x_blue_1": "authenticated"}
        self.send_calls: list[dict[str, Any]] = []
        self.open_login_calls: list[dict[str, Any]] = []
        self.restart_calls: list[str | None] = []
        self.next_send_error: Exception | None = None
        self.next_open_login_error: Exception | None = None

    def account_statuses(self) -> dict[str, str]:
        return dict(self._statuses)

    async def open_login_for_novnc(self, account_id: str, proxy_url: str | None = None) -> dict[str, Any]:
        self.open_login_calls.append({"account_id": account_id, "proxy_url": proxy_url})
        if self.next_open_login_error is not None:
            raise self.next_open_login_error
        self._statuses[account_id] = "awaiting_novnc_login"
        return {"ok": True, "account_id": account_id, "status": "awaiting_novnc_login"}

    async def send_dm(
        self,
        *,
        account_id: str,
        x_handle: str,
        dm_text: str,
        proxy_url: str | None = None,
        like_latest_post: bool = True,
    ) -> dict[str, Any]:
        self.send_calls.append(
            {
                "account_id": account_id,
                "x_handle": x_handle,
                "dm_text": dm_text,
                "proxy_url": proxy_url,
                "like_latest_post": like_latest_post,
            }
        )
        if self.next_send_error is not None:
            raise self.next_send_error
        return {
            "ok": True,
            "delivered": True,
            "account_id": account_id,
            "x_handle": x_handle.lstrip("@"),
            "pre_warm_liked": like_latest_post,
            "session_status": "authenticated",
        }

    async def restart_account(self, account_id: str | None = None) -> dict[str, Any]:
        self.restart_calls.append(account_id)
        return {"ok": True, "restarted": [account_id] if account_id else list(self._statuses.keys())}


def test_fastapi_health_endpoints_return_200_without_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("X_SIDECAR_TOKEN", raising=False)
    monkeypatch.setenv("DISPLAY", ":99")
    pool = _FakePool(tmp_path / "profiles")
    app = _MAIN_MOD.create_app(pool=pool)

    with TestClient(app) as client:
        r_hz = client.get("/healthz")
        assert r_hz.status_code == 200
        assert r_hz.json() == {"ok": True, "service": "softugc-x-sidecar"}

        r_h = client.get("/health")
        assert r_h.status_code == 200
        body = r_h.json()
        assert body["ok"] is True
        assert body["service"] == "softugc-x-sidecar"
        assert body["display"] == ":99"
        assert body["profiles_dir"] == str(tmp_path / "profiles")
        assert body["accounts"] == {"x_blue_1": "authenticated"}


def test_fastapi_dm_send_auth_fail_closed_and_bearer_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pool = _FakePool(tmp_path / "profiles")
    app = _MAIN_MOD.create_app(pool=pool)
    payload = {
        "account_id": "x_blue_1",
        "x_handle": "founder_one",
        "dm_text": "Hey — built 3 UGC concepts via SoftUGC for your launch.",
    }

    with TestClient(app) as client:
        # 1) Unset X_SIDECAR_TOKEN -> 503 fail-closed
        monkeypatch.delenv("X_SIDECAR_TOKEN", raising=False)
        r_unset = client.post("/v1/dm/send", json=payload, headers={"Authorization": "Bearer anything"})
        assert r_unset.status_code == 503
        assert "fail-closed" in r_unset.json()["detail"]
        assert pool.send_calls == []

        # 2) Blank X_SIDECAR_TOKEN -> 503 fail-closed
        monkeypatch.setenv("X_SIDECAR_TOKEN", "   ")
        r_blank = client.post("/v1/dm/send", json=payload, headers={"Authorization": "Bearer anything"})
        assert r_blank.status_code == 503
        assert pool.send_calls == []

        # 3) Configured token: missing / wrong scheme / wrong token -> 401
        monkeypatch.setenv("X_SIDECAR_TOKEN", "prod_sidecar_token_123456")

        r_missing = client.post("/v1/dm/send", json=payload)
        assert r_missing.status_code == 401

        r_basic = client.post("/v1/dm/send", json=payload, headers={"Authorization": "Basic dXNlcjpwYXNz"})
        assert r_basic.status_code == 401

        r_bad = client.post(
            "/v1/dm/send",
            json=payload,
            headers={"Authorization": "Bearer wrong_token_999999"},
        )
        assert r_bad.status_code == 401
        assert pool.send_calls == []


def test_fastapi_dm_send_blocks_legacy_brand_with_400(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("X_SIDECAR_TOKEN", "prod_sidecar_token_123456")
    pool = _FakePool(tmp_path / "profiles")
    app = _MAIN_MOD.create_app(pool=pool)
    headers = {"Authorization": "Bearer prod_sidecar_token_123456"}

    legacy_variants = (
        "Try " + "Creator" + "OS for your ad creatives",
        "Check out " + "creator" + " os today",
    )
    with TestClient(app) as client:
        for text in legacy_variants:
            resp = client.post(
                "/v1/dm/send",
                json={"account_id": "x_blue_1", "x_handle": "founder_one", "dm_text": text},
                headers=headers,
            )
            assert resp.status_code == 400
            assert "Sacred Rule 1" in resp.json()["detail"]
    assert pool.send_calls == []


def test_fastapi_dm_send_clean_200_and_error_mappings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret_tok = "prod_sidecar_token_123456"
    monkeypatch.setenv("X_SIDECAR_TOKEN", secret_tok)
    pool = _FakePool(tmp_path / "profiles")
    app = _MAIN_MOD.create_app(pool=pool)
    headers = {"Authorization": f"Bearer {secret_tok}"}

    with TestClient(app) as client:
        # 1) Clean send -> 200
        resp_ok = client.post(
            "/v1/dm/send",
            json={
                "account_id": "x_blue_1",
                "x_handle": "@founder_one",
                "dm_text": "Hey — saw your Meta ads running 28d; SoftUGC makes fresh AI UGC angles.",
                "proxy_url": "http://u:p@gate.nodemaven.com:8080",
                "pre_warm": {"enabled": True, "like_latest_post": True},
            },
            headers=headers,
        )
        assert resp_ok.status_code == 200
        data_ok = resp_ok.json()
        assert data_ok["ok"] is True
        assert data_ok["delivered"] is True
        assert data_ok["account_id"] == "x_blue_1"
        assert data_ok["x_handle"] == "founder_one"
        assert data_ok["pre_warm_liked"] is True
        assert data_ok["message_id"].startswith("xsidecar:founder_one:")
        assert pool.send_calls[-1]["like_latest_post"] is True

        # Pre-warm disabled passes like_latest_post=False
        resp_no_like = client.post(
            "/v1/dm/send",
            json={
                "account_id": "x_blue_1",
                "x_handle": "founder_two",
                "dm_text": "SoftUGC quick note",
                "pre_warm": {"enabled": False, "like_latest_post": True},
            },
            headers=headers,
        )
        assert resp_no_like.status_code == 200
        assert pool.send_calls[-1]["like_latest_post"] is False

        # 2) SessionExpiredError -> 409 with error_kind="session_expired" + redaction
        pool.next_send_error = _BROWSER_MOD.SessionExpiredError(
            f"Redirected to /i/flow/login via http://proxyu:proxyp@gate.nodemaven.com:8080 token={secret_tok}"
        )
        resp_expired = client.post(
            "/v1/dm/send",
            json={"account_id": "x_blue_1", "x_handle": "founder_one", "dm_text": "SoftUGC ping"},
            headers=headers,
        )
        assert resp_expired.status_code == 409
        det_exp = resp_expired.json()["detail"]
        assert det_exp["error_kind"] == "session_expired"
        assert det_exp["session_status"] == "session_expired"
        assert "proxyu:proxyp" not in det_exp["detail"]
        assert secret_tok not in det_exp["detail"]

        # 3) ChallengeBlockedError (subclass of SessionExpiredError) -> 409 with error_kind="challenge_blocked"
        pool.next_send_error = _BROWSER_MOD.ChallengeBlockedError(
            f"Hit Arkose challenge using Bearer {secret_tok}"
        )
        resp_chal = client.post(
            "/v1/dm/send",
            json={"account_id": "x_blue_1", "x_handle": "founder_one", "dm_text": "SoftUGC ping"},
            headers=headers,
        )
        assert resp_chal.status_code == 409
        det_chal = resp_chal.json()["detail"]
        assert det_chal["error_kind"] == "challenge_blocked"
        assert det_chal["session_status"] == "challenge_blocked"
        assert secret_tok not in det_chal["detail"]

        # 4) ValueError -> 400
        pool.next_send_error = ValueError("Invalid X handle")
        resp_val = client.post(
            "/v1/dm/send",
            json={"account_id": "x_blue_1", "x_handle": "bad/handle", "dm_text": "SoftUGC ping"},
            headers=headers,
        )
        assert resp_val.status_code == 400

        # 5) BrowserUnavailableError -> 503 (secrets redacted)
        pool.next_send_error = _BROWSER_MOD.BrowserUnavailableError(
            f"Playwright crash with http://u:secretpw@gate.nodemaven.com:8080 {secret_tok}"
        )
        resp_unavail = client.post(
            "/v1/dm/send",
            json={"account_id": "x_blue_1", "x_handle": "founder_one", "dm_text": "SoftUGC ping"},
            headers=headers,
        )
        assert resp_unavail.status_code == 503
        assert "u:secretpw" not in resp_unavail.json()["detail"]
        assert secret_tok not in resp_unavail.json()["detail"]

        # 6) Unexpected RuntimeError -> 502 (secrets redacted)
        pool.next_send_error = RuntimeError(
            f"DOM error socks5://su:sp@198.51.100.10:1080 Bearer {secret_tok}"
        )
        resp_502 = client.post(
            "/v1/dm/send",
            json={"account_id": "x_blue_1", "x_handle": "founder_one", "dm_text": "SoftUGC ping"},
            headers=headers,
        )
        assert resp_502.status_code == 502
        assert "su:sp" not in resp_502.json()["detail"]
        assert secret_tok not in resp_502.json()["detail"]

        # 7) open-login & browser restart endpoints require Bearer and delegate cleanly
        pool.next_send_error = None
        r_login = client.post(
            "/v1/accounts/x_blue_1/open-login",
            json={"proxy_url": "http://u:p@gate.nodemaven.com:8080"},
            headers=headers,
        )
        assert r_login.status_code == 200
        assert r_login.json()["status"] == "awaiting_novnc_login"

        r_restart = client.post("/v1/browser/restart", json={"account_id": "x_blue_1"}, headers=headers)
        assert r_restart.status_code == 200
        assert r_restart.json() == {"ok": True, "restarted": ["x_blue_1"]}


def test_browser_pool_recreates_context_on_proxy_change_and_unifies_stripped_locks(
    tmp_path: Path,
):
    launch_calls: list[dict[str, Any]] = []
    created_contexts: list[_FakeContext] = []

    class _FakeChromium:
        async def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
            launch_calls.append(dict(kwargs))
            ctx = _FakeContext(_FakePage(final_url="https://x.com/home"))
            created_contexts.append(ctx)
            return ctx

    class _FakePlaywright:
        chromium = _FakeChromium()

        async def stop(self) -> None:
            return None

    async def _run() -> None:
        pool = _BROWSER_MOD.MaritimeXBrowserPool(profiles_root=tmp_path)
        pool._playwright = _FakePlaywright()

        # 1) Unproxied launch (e.g. from poll-replies without proxy_url)
        ctx1 = await pool._ensure_context("x_blue_1", proxy_url=None)
        profile_dir = tmp_path / "x_blue_1"
        marker = profile_dir / "session_cookie_marker.txt"
        marker.write_text("persist-me", encoding="utf-8")
        assert len(launch_calls) == 1
        assert "proxy" not in launch_calls[0]

        # 2) Whitespace-padded account_id shares the exact same lock & context (no lock split)
        assert pool._lock_for("x_blue_1") is pool._lock_for("  x_blue_1  ")
        ctx1_again = await pool._ensure_context("  x_blue_1  ", proxy_url=None)
        assert ctx1_again is ctx1
        assert len(launch_calls) == 1
        assert list(pool._contexts.keys()) == ["x_blue_1"]

        # 3) Subsequent call with proxy_url closes unproxied context & launches proxied one
        ctx2 = await pool._ensure_context(
            "x_blue_1",
            proxy_url="http://nm_u:p%40ss_1@gate.nodemaven.com:8080",
        )
        assert ctx1.closed is True
        assert ctx2 is not ctx1
        assert len(launch_calls) == 2
        assert launch_calls[1]["proxy"] == {
            "server": "http://gate.nodemaven.com:8080",
            "username": "nm_u",
            "password": "p@ss_1",
        }
        assert marker.read_text(encoding="utf-8") == "persist-me"

        # 4) Same proxy_url reuses ctx2 without recreating
        ctx2_again = await pool._ensure_context(
            "x_blue_1",
            proxy_url="http://nm_u:p%40ss_1@gate.nodemaven.com:8080",
        )
        assert ctx2_again is ctx2
        assert len(launch_calls) == 2

        # 5) Proxy rotation recreates context with new proxy_cfg
        ctx3 = await pool._ensure_context(
            "x_blue_1",
            proxy_url="https://u2:pw2@proxy.example.com:8443",
        )
        assert ctx2.closed is True
        assert ctx3 is not ctx2
        assert len(launch_calls) == 3
        assert launch_calls[2]["proxy"] == {
            "server": "https://proxy.example.com:8443",
            "username": "u2",
            "password": "pw2",
        }

        # 6) Invalid/SSRF proxy fails fast WITHOUT closing healthy ctx3
        with pytest.raises(ValueError):
            await pool._ensure_context("x_blue_1", proxy_url="http://127.0.0.1:6080")
        assert ctx3.closed is False
        assert pool._contexts["x_blue_1"] is ctx3

        # 7) Invalid account_id never pollutes _locks; unknown valid ID in restart_account does not grow _locks
        with pytest.raises(ValueError):
            pool._lock_for("../escape")
        with pytest.raises(ValueError):
            await pool.restart_account("../escape")
        assert list(pool._locks.keys()) == ["x_blue_1"]

        res_unknown = await pool.restart_account("never_started_99")
        assert res_unknown["restarted"] == []
        assert list(pool._locks.keys()) == ["x_blue_1"]

        res_known = await pool.restart_account("  x_blue_1  ")
        assert res_known["restarted"] == ["x_blue_1"]
        assert ctx3.closed is True
        assert "x_blue_1" not in pool._contexts
        assert "x_blue_1" not in pool._context_proxies
        assert marker.read_text(encoding="utf-8") == "persist-me"

    asyncio.run(_run())


def test_fastapi_poll_replies_pins_report_url_origin_forwards_proxy_and_handles_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret_tok = "prod_sidecar_token_123456"
    monkeypatch.setenv("X_SIDECAR_TOKEN", secret_tok)
    pool = _FakePool(tmp_path / "profiles")

    poller_calls: list[dict[str, Any]] = []
    poller_behavior: dict[str, Any] = {"mode": "ok"}

    async def fake_poll_account_replies(
        p: Any,
        account_id: str,
        *,
        known_handles: set[str] | None = None,
        report_url: str | None = None,
        api_token: str | None = None,
        timeout_ms: int = 25000,
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        poller_calls.append(
            {
                "account_id": account_id,
                "known_handles": known_handles,
                "report_url": report_url,
                "api_token": api_token,
                "timeout_ms": timeout_ms,
                "proxy_url": proxy_url,
            }
        )
        mode = poller_behavior["mode"]
        if mode == "rate_limit":
            raise _BROWSER_MOD.RateLimitedError("Rate limit exceeded on /messages")
        if mode == "leak_err":
            raise RuntimeError(
                f"Poll crashed with pw=my_poll_proxy_secret_88 token={secret_tok}"
            )
        return {"ok": True, "account_id": account_id, "replies": [], "replies_found": 0}

    monkeypatch.setattr(_MAIN_MOD, "_load_reply_poller", lambda: fake_poll_account_replies)
    headers = {"Authorization": f"Bearer {secret_tok}"}

    # Case A: CRMTG_REPORT_URL unset -> any request report_url override returns 400 (never exfiltrates token)
    monkeypatch.delenv("CRMTG_REPORT_URL", raising=False)
    app_no_cfg = _MAIN_MOD.create_app(pool=pool)
    with TestClient(app_no_cfg) as client:
        r_exfil = client.post(
            "/v1/dm/poll-replies",
            json={"account_id": "x_blue_1", "report_url": "https://attacker.example/steal"},
            headers=headers,
        )
        assert r_exfil.status_code == 400
        assert poller_calls == []

    # Case B: CRMTG_REPORT_URL configured -> cross-origin / metadata / scheme-downgrade / port-mismatch rejected
    app_cfg = _MAIN_MOD.create_app(
        pool=pool,
        report_url="https://crm.softugc.com/api/x-dm/report",
    )
    with TestClient(app_cfg) as client:
        for bad_report in (
            "https://attacker.example/api/x-dm/report",
            "http://169.254.169.254/latest/meta-data",
            "http://crm.softugc.com/api/x-dm/report",
            "https://crm.softugc.com:8443/api/x-dm/report",
            "https://user:pass@crm.softugc.com/api/x-dm/report",
        ):
            r_bad = client.post(
                "/v1/dm/poll-replies",
                json={"account_id": "x_blue_1", "report_url": bad_report},
                headers=headers,
            )
            assert r_bad.status_code == 400, f"Expected 400 for {bad_report}, got {r_bad.status_code}"
        assert poller_calls == []

        # SSRF proxy_url is also blocked with 400 before poller runs
        r_bad_proxy = client.post(
            "/v1/dm/poll-replies",
            json={"account_id": "x_blue_1", "proxy_url": "http://169.254.169.254:80"},
            headers=headers,
        )
        assert r_bad_proxy.status_code == 400
        assert poller_calls == []

        # Exact origin match + valid proxy_url -> 200 and forwards proxy_url + stripped account_id
        r_ok = client.post(
            "/v1/dm/poll-replies",
            json={
                "account_id": "  x_blue_1  ",
                "report_url": "https://crm.softugc.com:443/api/x-dm/report",
                "proxy_url": "http://nm_u:my_poll_proxy_secret_88@gate.nodemaven.com:8080",
            },
            headers=headers,
        )
        assert r_ok.status_code == 200
        assert len(poller_calls) == 1
        assert poller_calls[0]["account_id"] == "x_blue_1"
        assert poller_calls[0]["proxy_url"] == "http://nm_u:my_poll_proxy_secret_88@gate.nodemaven.com:8080"
        assert poller_calls[0]["report_url"] == "https://crm.softugc.com:443/api/x-dm/report"

        # RateLimitedError from reply_poller -> HTTP 429 and updates limiter backoff
        poller_behavior["mode"] = "rate_limit"
        r_429 = client.post(
            "/v1/dm/poll-replies",
            json={
                "account_id": "x_blue_1",
                "proxy_url": "http://nm_u:my_poll_proxy_secret_88@gate.nodemaven.com:8080",
            },
            headers=headers,
        )
        assert r_429.status_code == 429
        assert r_429.json()["detail"]["error_kind"] == "rate_limited"
        assert app_cfg.state.rate_limiter.snapshot("x_blue_1").consecutive_429 == 1

        # Proxy password & token redacted on poll-replies 502 error
        poller_behavior["mode"] = "leak_err"
        app_cfg.state.rate_limiter._accounts["x_blue_1"].cooldown_until = 0.0
        r_502 = client.post(
            "/v1/dm/poll-replies",
            json={
                "account_id": "x_blue_1",
                "proxy_url": "http://nm_u:my_poll_proxy_secret_88@gate.nodemaven.com:8080",
            },
            headers=headers,
        )
        assert r_502.status_code == 502
        assert "my_poll_proxy_secret_88" not in r_502.json()["detail"]
        assert secret_tok not in r_502.json()["detail"]


def test_fastapi_validates_account_id_before_limiter_open_login_redaction_and_lead_id_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret_tok = "prod_sidecar_token_123456"
    monkeypatch.setenv("X_SIDECAR_TOKEN", secret_tok)
    pool = _FakePool(tmp_path / "profiles")
    emitted_reports: list[tuple[str | None, str | None, dict[str, Any]]] = []

    async def capture_report(
        url: str | None, token: str | None, payload: dict[str, Any]
    ) -> bool:
        emitted_reports.append((url, token, dict(payload)))
        return True

    app = _MAIN_MOD.create_app(
        pool=pool,
        report_url="https://crm.softugc.com/api/x-dm/report",
        report_fn=capture_report,
    )
    headers = {"Authorization": f"Bearer {secret_tok}"}

    with TestClient(app) as client:
        # 1) Invalid account_id rejected BEFORE limiter.slot / restart_account -> zero /health pollution
        for bad_id in ("../escape", "bad id", "acct.dot", "   "):
            r_send = client.post(
                "/v1/dm/send",
                json={"account_id": bad_id, "x_handle": "founder_one", "dm_text": "SoftUGC ping"},
                headers=headers,
            )
            assert r_send.status_code == 400
            r_rst = client.post(
                "/v1/browser/restart",
                json={"account_id": bad_id},
                headers=headers,
            )
            assert r_rst.status_code == 400
        assert client.get("/health").json()["account_rate_limits"] == {}
        assert pool.send_calls == []
        assert pool.restart_calls == []

        # 2) open_login redacts secrets on ValueError (400) AND unexpected Exception (502)
        pool.next_open_login_error = ValueError(
            f"Bad proxy config password=login_secret_pw_99 token={secret_tok}"
        )
        r_login_400 = client.post(
            "/v1/accounts/x_blue_1/open-login",
            json={"proxy_url": "http://u:login_secret_pw_99@gate.nodemaven.com:8080"},
            headers=headers,
        )
        assert r_login_400.status_code == 400
        assert "login_secret_pw_99" not in r_login_400.json()["detail"]
        assert secret_tok not in r_login_400.json()["detail"]

        pool.next_open_login_error = RuntimeError(
            f"Xvfb crash with login_secret_pw_99 and Bearer {secret_tok}"
        )
        r_login_502 = client.post(
            "/v1/accounts/x_blue_1/open-login",
            json={"proxy_url": "http://u:login_secret_pw_99@gate.nodemaven.com:8080"},
            headers=headers,
        )
        assert r_login_502.status_code == 502
        assert "login_secret_pw_99" not in r_login_502.json()["detail"]
        assert secret_tok not in r_login_502.json()["detail"]
        pool.next_open_login_error = None

        # 3) send_dm redacts standalone request proxy password in extra_secrets
        pool.next_send_error = RuntimeError("Proxy auth failed for dm_proxy_pw_77")
        r_send_502 = client.post(
            "/v1/dm/send",
            json={
                "account_id": "x_blue_1",
                "x_handle": "founder_one",
                "dm_text": "SoftUGC ping",
                "proxy_url": "http://u:dm_proxy_pw_77@gate.nodemaven.com:8080",
            },
            headers=headers,
        )
        assert r_send_502.status_code == 502
        assert "dm_proxy_pw_77" not in r_send_502.json()["detail"]
        pool.next_send_error = None

        # 4) send_dm strips account_id and forwards optional lead_id in CRMTG_REPORT_URL callback
        r_ok = client.post(
            "/v1/dm/send",
            json={
                "account_id": "  x_blue_1  ",
                "x_handle": "@founder_one",
                "dm_text": "SoftUGC quick hello",
                "lead_id": 42,
            },
            headers=headers,
        )
        assert r_ok.status_code == 200
        assert pool.send_calls[-1]["account_id"] == "x_blue_1"
        assert len(emitted_reports) == 1
        rep_url, rep_tok, rep_payload = emitted_reports[0]
        assert rep_url == "https://crm.softugc.com/api/x-dm/report"
        assert rep_tok == secret_tok
        assert rep_payload["event"] == "sent"
        assert rep_payload["account_id"] == "x_blue_1"
        assert rep_payload["lead_id"] == 42

        # Also verify lead_id is included on challenge_blocked callback
        pool.next_send_error = _BROWSER_MOD.ChallengeBlockedError("Turnstile")
        r_chal = client.post(
            "/v1/dm/send",
            json={
                "account_id": "x_blue_1",
                "x_handle": "@founder_two",
                "dm_text": "SoftUGC quick hello",
                "lead_id": 99,
            },
            headers=headers,
        )
        assert r_chal.status_code == 409
        assert emitted_reports[-1][2]["event"] == "challenge_blocked"
        assert emitted_reports[-1][2]["lead_id"] == 99


# ---------------------------------------------------------------------------
# 7. Static Container Security Checks (Dockerfile, docker-compose.yml, start.sh)
# ---------------------------------------------------------------------------


def test_x_sidecar_dockerfile_non_root_and_xvfb_hardening():
    dockerfile = _SIDECAR_DIR / "Dockerfile"
    assert dockerfile.is_file()
    raw = dockerfile.read_text(encoding="utf-8")

    # Non-root softugc user must be created and be the final USER directive
    assert "useradd" in raw and "softugc" in raw
    user_lines = [
        line.strip()
        for line in raw.splitlines()
        if re.match(r"^\s*USER\s+", line)
    ]
    assert user_lines, "Dockerfile must declare a USER directive"
    assert user_lines[-1] == "USER softugc"

    # Headed Xvfb + noVNC dependencies & local healthcheck
    for required_pkg in ("xvfb", "x11vnc", "novnc", "websockify", "fluxbox"):
        assert required_pkg in raw
    assert "DISPLAY=:99" in raw
    assert "chmod 0755 /app/start.sh" in raw
    assert 'ENTRYPOINT ["/app/start.sh"]' in raw
    assert "http://127.0.0.1:8821/healthz" in raw


def test_x_sidecar_docker_compose_loopback_ports_and_isolation():
    compose = _SIDECAR_DIR / "docker-compose.yml"
    assert compose.is_file()
    raw = compose.read_text(encoding="utf-8")

    # Required loopback-only host bindings for API (8821) and noVNC (6080)
    assert '"127.0.0.1:8821:8821"' in raw or "127.0.0.1:8821:8821" in raw
    assert '"127.0.0.1:6080:6080"' in raw or "127.0.0.1:6080:6080" in raw

    # Every published port mapping must bind strictly to 127.0.0.1 (never wildcard 0.0.0.0 or bare port)
    ports_block = re.search(r"^\s*ports:\s*\n((?:\s+-\s+.+\n)+)", raw, flags=re.MULTILINE)
    assert ports_block is not None, "docker-compose.yml must declare ports:"
    port_entries = [
        line.strip().lstrip("-").strip().strip("\"'")
        for line in ports_block.group(1).splitlines()
        if line.strip().startswith("-")
    ]
    assert len(port_entries) == 2
    for entry in port_entries:
        assert entry.startswith("127.0.0.1:"), f"Non-loopback port mapping forbidden: {entry}"

    # Fail-closed required token, init reaper, named volume (no root-owned host bind mount), zero crm.db coupling
    assert "${X_SIDECAR_TOKEN:?" in raw
    assert re.search(r"^\s*init:\s*true\b", raw, flags=re.MULTILINE), "docker-compose.yml must set init: true"
    assert "x_sidecar_profiles:/app/.browser-profiles" in raw
    assert "./profiles:/app/.browser-profiles" not in raw
    assert re.search(r"^volumes:\s*\n\s+x_sidecar_profiles:\s*$", raw, flags=re.MULTILINE)
    assert "crm.db" not in raw
    assert "/opt/crmtg" not in raw


def test_x_sidecar_start_sh_executable_and_loopback_xvfb_vnc():
    start_sh = _SIDECAR_DIR / "start.sh"
    assert start_sh.is_file()

    # Executable bit must be set on disk
    mode = start_sh.stat().st_mode
    assert bool(mode & stat.S_IXUSR), "deploy/x-sidecar/start.sh must have owner executable bit set"
    assert os.access(start_sh, os.X_OK), "deploy/x-sidecar/start.sh must be executable"

    # Valid bash syntax
    syntax = subprocess.run(
        ["bash", "-n", str(start_sh)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    raw = start_sh.read_text(encoding="utf-8")
    assert raw.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in raw

    # Xvfb with -nolisten tcp (no network X11 listener)
    assert re.search(r"Xvfb\b.*-nolisten\s+tcp", raw), "Xvfb must run with -nolisten tcp"

    # x11vnc strictly bound to loopback 127.0.0.1, umask 077 before writing password file
    assert re.search(r"X11VNC_ARGS=.*-listen\s+127\.0\.0\.1", raw) or re.search(
        r"x11vnc\b.*-listen\s+127\.0\.0\.1", raw
    ), "x11vnc must bind strictly to -listen 127.0.0.1"
    umask_idx = raw.find("umask 077")
    storepw_idx = raw.find("x11vnc -storepasswd")
    assert umask_idx != -1 and storepw_idx != -1 and umask_idx < storepw_idx
    assert "chmod 0600 /tmp/.novnc.passwd" in raw
    assert "websockify --web=/usr/share/novnc" in raw
    assert "127.0.0.1:5900" in raw
    assert 'NOVNC_BIND_HOST="${NOVNC_BIND_HOST:-127.0.0.1}"' in raw

    # uvicorn tracked as child + wait (never exec, so trap cleanup removes /tmp/.novnc.passwd)
    assert "exec uvicorn" not in raw
    assert "uvicorn app.main:create_app" in raw
    assert 'wait "$UVICORN_PID"' in raw
    assert "rm -f /tmp/.novnc.passwd" in raw
    assert '--forwarded-allow-ips "127.0.0.1"' in raw
    assert '--forwarded-allow-ips "*"' not in raw
    assert "--workers 1" in raw
