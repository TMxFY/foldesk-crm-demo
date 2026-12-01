"""Unit & integration tests for Maritime X Sidecar Bridge and cold Trojan auto-enqueue guard."""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.x_dm_worker as x_dm_worker  # noqa: E402
from leadgen.vps_autonomous_replenish import (  # noqa: E402
    is_cold_trojan_demo_auto_enqueue_enabled,
)


def _load_maritime_x_module(name: str, filename: str) -> Any:
    mod_path = ROOT / "deploy" / "maritime-x" / filename
    spec = importlib.util.spec_from_file_location(name, mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bridge_mod = _load_maritime_x_module("maritime_x_bridge_test_mod", "bridge.py")
dispatch_mod = _load_maritime_x_module("maritime_x_dispatch_test_mod", "maritime_x_dispatch.py")


class _FakeHTTPResp:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = int(status)
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResp:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class _FakeMaritimeAPI:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.vm_status = "sleeping"
        self.vm_mode = "agent"
        self.sleep_409 = False
        self.next_exec_status = 200
        self.next_exec_body: dict[str, Any] = {"ok": True, "delivered": True, "message_id": "m-1"}
        self.fail_metadata_with_secret: str | None = None

    def __call__(self, req: Request, timeout: float = 30.0) -> _FakeHTTPResp:
        parsed = urlparse(req.full_url)
        method = req.get_method().upper()
        body = req.data or b""
        hdrs = {k.lower(): v for k, v in req.header_items()}
        self.calls.append(
            {
                "method": method,
                "path": parsed.path,
                "query": parsed.query,
                "body": body,
                "headers": hdrs,
                "timeout": timeout,
            }
        )

        if parsed.path == "/api/v1/computers/vm-x-1" and method == "GET":
            if self.fail_metadata_with_secret:
                raise HTTPError(
                    req.full_url,
                    502,
                    f"bad gateway {self.fail_metadata_with_secret}",
                    None,
                    io.BytesIO(f"token={self.fail_metadata_with_secret}".encode("utf-8")),
                )
            return _FakeHTTPResp(
                200,
                json.dumps(
                    {"status": self.vm_status, "mode": self.vm_mode, "errorMessage": None}
                ).encode("utf-8"),
            )

        if parsed.path == "/api/v1/computers/vm-x-1/files":
            qs = parse_qs(parsed.query)
            fpath = unquote((qs.get("path") or [""])[0])
            if method == "PUT":
                self.files[fpath] = body
                return _FakeHTTPResp(200, b'{"ok":true}')
            if method == "GET":
                if fpath not in self.files:
                    raise HTTPError(req.full_url, 404, "Not Found", None, io.BytesIO(b"missing"))
                return _FakeHTTPResp(200, self.files[fpath])

        if parsed.path == "/api/v1/computers/vm-x-1/exec" and method == "POST":
            payload = json.loads(body.decode("utf-8"))
            cmd = str(payload.get("command") or "")
            if cmd.startswith("rm -f"):
                return _FakeHTTPResp(200, json.dumps({"exitCode": 0, "stdout": ""}).encode("utf-8"))

            if " inline " in cmd:
                b64_arg = cmd.rsplit(" inline ", 1)[1].strip("'\"")
                _env = json.loads(base64.b64decode(b64_arg).decode("utf-8"))
                out_env = {
                    "status": self.next_exec_status,
                    "headers": {"Content-Type": "application/json"},
                    "body_b64": base64.b64encode(
                        json.dumps(self.next_exec_body).encode("utf-8")
                    ).decode("ascii"),
                }
                stdout = f"===SOFTUGC_X_RESP_BEGIN===\n{json.dumps(out_env)}\n===SOFTUGC_X_RESP_END===\n"
                return _FakeHTTPResp(200, json.dumps({"exitCode": 0, "stdout": stdout}).encode("utf-8"))

            # Staged file runner simulation: stage response file back in self.files
            resp_path = cmd.rsplit(" ", 1)[1].strip("'\"")
            req_path = cmd.rsplit(" ", 2)[1].strip("'\"")
            assert req_path in self.files, "staged request file must exist before exec"
            out_env = {
                "status": self.next_exec_status,
                "headers": {"Content-Type": "application/json"},
                "body_b64": base64.b64encode(
                    json.dumps(self.next_exec_body).encode("utf-8")
                ).decode("ascii"),
            }
            self.files[resp_path] = (
                f"===SOFTUGC_X_RESP_BEGIN===\n{json.dumps(out_env)}\n===SOFTUGC_X_RESP_END===\n"
            ).encode("utf-8")
            self.vm_status = "awake"
            return _FakeHTTPResp(200, json.dumps({"exitCode": 0, "stdout": '{"ok":true}'}).encode("utf-8"))

        if parsed.path == "/api/v1/computers/vm-x-1/viewer" and method == "POST":
            self.vm_mode = "human"
            self.vm_status = "awake"
            return _FakeHTTPResp(
                200,
                json.dumps(
                    {
                        "url": "https://view.maritime.sh/c/vm-x-1?t=viewer-secret-tok",
                        "expiresAt": "2026-12-01T15:00:00Z",
                        "mode": "control",
                    }
                ).encode("utf-8"),
            )

        if parsed.path == "/api/v1/computers/vm-x-1/takeover/complete" and method == "POST":
            self.vm_mode = "agent"
            return _FakeHTTPResp(
                200,
                json.dumps({"ok": True, "mode": "agent", "screenshot": "base64img"}).encode("utf-8"),
            )

        if parsed.path == "/api/v1/computers/vm-x-1/sleep" and method == "POST":
            if self.sleep_409:
                raise HTTPError(req.full_url, 409, "Human takeover active", None, io.BytesIO(b"human"))
            self.vm_status = "sleeping"
            return _FakeHTTPResp(200, json.dumps({"status": "sleeping"}).encode("utf-8"))

        raise AssertionError(f"Unexpected Maritime API call: {method} {parsed.path}")


def _http_call(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, body: Any = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        req_hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=req_hdrs, method=method)
    try:
        with urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw or "{}")
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), json.loads(raw or "{}")


def _start_test_bridge(fake: _FakeMaritimeAPI, *, required_token: str | None = "test-sidecar-tok") -> tuple[Any, Any, str]:
    br = bridge_mod.MaritimeXBridge(
        computer_id="vm-x-1",
        api_key="maritime-secret-key",
        api_base="https://api.maritime.sh",
        idle_sleep_seconds=60.0,
        health_cache_ttl=20.0,
        urlopen_fn=fake,
        health_cache={},
        retry_delay_s=0.0,
    )
    srv = bridge_mod.create_server("127.0.0.1", 0, bridge=br, required_token=required_token)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, br, f"http://127.0.0.1:{port}"


def test_healthz_and_zero_wake_cached_health() -> None:
    fake = _FakeMaritimeAPI()
    srv, _br, base = _start_test_bridge(fake)
    try:
        st_hz, body_hz = _http_call(f"{base}/healthz")
        assert st_hz == 200
        assert body_hz["ok"] is True
        assert fake.calls == []

        st1, b1 = _http_call(f"{base}/health")
        assert st1 == 200
        assert b1["cached"] is False
        assert b1["sleeping"] is True
        assert b1["maritime_computer_id"] == "vm-x-1"
        assert len(fake.calls) == 1

        st2, b2 = _http_call(f"{base}/health")
        assert st2 == 200
        assert b2["cached"] is True
        assert len(fake.calls) == 1

        st_deep, b_deep = _http_call(f"{base}/health?deep=1")
        assert st_deep == 200
        assert b_deep["deep"] is True
        assert any(c["path"].endswith("/exec") for c in fake.calls)
    finally:
        srv.shutdown()
        srv.server_close()


def test_fail_closed_bearer_auth_and_secret_safe_staged_dm_send() -> None:
    fake = _FakeMaritimeAPI()
    srv_unconf, _br0, base0 = _start_test_bridge(fake, required_token="")
    try:
        st, body = _http_call(f"{base0}/v1/takeover/start", method="POST", body={})
        assert st == 503
        assert "not configured" in body["detail"].lower()
    finally:
        srv_unconf.shutdown()
        srv_unconf.server_close()

    srv, _br, base = _start_test_bridge(fake, required_token="tok-xyz-123")
    try:
        for ep in ("/v1/takeover/start", "/v1/takeover/complete", "/v1/sleep", "/v1/dm/send"):
            st_no, _ = _http_call(f"{base}{ep}", method="POST", body={})
            assert st_no == 401
            st_bad, _ = _http_call(
                f"{base}{ep}",
                method="POST",
                headers={"Authorization": "Bearer wrong-tok"},
                body={},
            )
            assert st_bad == 401

        # End-to-end integration with app.x_dm_worker.send_x_dm_via_maritime_sidecar
        res = x_dm_worker.send_x_dm_via_maritime_sidecar(
            account={"id": "x_blue_1", "proxy_url": "http://nmuser:superProxyPass99@gate.nodemaven.com:8080", "x_blue": True},
            candidate={"lead_id": 42, "x_handle": "targetbrand"},
            dm_text="Hey Alex, saw your Meta ads running and wanted to share a quick note.",
            base_url=base,
            api_token="tok-xyz-123",
        )
        assert res["ok"] is True
        assert res["delivered"] is True

        exec_cmds = [json.loads(c["body"].decode("utf-8"))["command"] for c in fake.calls if c["path"].endswith("/exec")]
        assert any("'file'" in cmd for cmd in exec_cmds)
        for cmd in exec_cmds:
            assert "superProxyPass99" not in cmd
            assert "tok-xyz-123" not in cmd

        put_calls = [c for c in fake.calls if c["path"].endswith("/files") and c["method"] == "PUT"]
        assert len(put_calls) == 1
        staged_q = unquote((parse_qs(put_calls[0]["query"]).get("path") or [""])[0])
        assert staged_q.startswith("/home/desk/"), f"unexpected stage root: {staged_q}"
        staged_env = json.loads(put_calls[0]["body"].decode("utf-8"))
        assert "authorization" not in {k.lower() for k in staged_env["headers"]}
        assert "superProxyPass99" in base64.b64decode(staged_env["body_b64"]).decode("utf-8")

        # Fail-closed 409 session_expired propagation
        fake.next_exec_status = 409
        fake.next_exec_body = {
            "detail": {
                "error_kind": "session_expired",
                "session_status": "session_expired",
                "detail": "Redirected to /i/flow/login",
            }
        }
        with pytest.raises(x_dm_worker.XDMSessionExpiredError):
            x_dm_worker.send_x_dm_via_maritime_sidecar(
                account={"id": "x_blue_1", "proxy_url": "http://nmuser:superProxyPass99@gate.nodemaven.com:8080", "x_blue": True},
                candidate={"lead_id": 43, "x_handle": "otherbrand"},
                dm_text="Hey there!",
                base_url=base,
                api_token="tok-xyz-123",
            )
    finally:
        srv.shutdown()
        srv.server_close()


def test_takeover_pauses_reaper_and_complete_resumes_auto_sleep() -> None:
    fake = _FakeMaritimeAPI()
    srv, br, base = _start_test_bridge(fake, required_token="tok-takeover")
    try:
        fake.next_exec_status = 200
        fake.next_exec_body = {"ok": True, "account_id": "x_blue_1", "status": "awaiting_novnc_login"}
        st, body = _http_call(
            f"{base}/v1/takeover/start",
            method="POST",
            headers={"Authorization": "Bearer tok-takeover"},
            body={"reason": "X Blue login", "ttl_s": 1800, "open_login_account_id": "x_blue_1"},
        )
        assert st == 200
        assert body["url"] == "https://view.maritime.sh/c/vm-x-1?t=viewer-secret-tok"
        assert body["open_login"]["status"] == "awaiting_novnc_login"

        # Auto-sleep must NEVER interrupt human takeover mode
        br._last_exec_done_mono = 0.0
        assert br.reap_idle_once(now_mono=999999.0) is False

        st_done, b_done = _http_call(
            f"{base}/v1/takeover/complete",
            method="POST",
            headers={"Authorization": "Bearer tok-takeover"},
            body={"success": True, "note": "Logged in 3 X accounts"},
        )
        assert st_done == 200
        assert b_done["has_screenshot"] is True
        takeover_complete_call = [c for c in fake.calls if c["path"].endswith("/takeover/complete")][-1]
        assert takeover_complete_call["headers"]["authorization"] == "Bearer viewer-secret-tok"

        # Now after idle_sleep_seconds, reaper puts VM to sleep
        br._last_exec_done_mono = 100.0
        assert br.reap_idle_once(now_mono=170.0) is True
        assert fake.vm_status == "sleeping"

        # 409 on /sleep marks human mode instead of crashing
        br._wake_required = br._needs_sleep = True
        br._last_exec_done_mono = 100.0
        fake.sleep_409 = True
        assert br.reap_idle_once(now_mono=200.0) is False
        assert br._last_mode == "human"
    finally:
        srv.shutdown()
        srv.server_close()


def test_secret_redaction_in_upstream_error_responses() -> None:
    fake = _FakeMaritimeAPI()
    fake.fail_metadata_with_secret = "maritime-secret-key http://nm:proxySec99@gate.nodemaven.com:8080"
    srv, _br, base = _start_test_bridge(fake, required_token="tok-sec")
    try:
        st, body = _http_call(f"{base}/health")
        assert st == 502
        detail = str(body.get("detail") or "")
        assert "maritime-secret-key" not in detail
        assert "proxySec99" not in detail
        assert "[redacted]" in detail
    finally:
        srv.shutdown()
        srv.server_close()


def test_guest_dispatcher_file_mode_round_trip(tmp_path: Path) -> None:
    seen_reqs: list[dict[str, Any]] = []

    class _MockSidecar(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            seen_reqs.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": body,
                }
            )
            self.send_response(409)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"detail":{"error_kind":"challenge_blocked"}}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockSidecar)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        env_path = tmp_path / ".env"
        env_path.write_text(f"X_SIDECAR_TOKEN=guest-tok-77\nX_SIDECAR_PORT={port}\n", encoding="utf-8")
        req_path = tmp_path / "req.json"
        resp_path = tmp_path / "resp.json"
        inner_body = json.dumps({"account_id": "x_blue_1", "x_handle": "acme"}).encode("utf-8")
        req_path.write_text(
            json.dumps(
                {
                    "method": "POST",
                    "path": "/v1/dm/send",
                    "headers": {"Content-Type": "application/json", "Authorization": "Bearer wrong-forwarded"},
                    "body_b64": base64.b64encode(inner_body).decode("ascii"),
                }
            ),
            encoding="utf-8",
        )
        raw_bytes = req_path.read_bytes()
        req_path.unlink()
        resp = dispatch_mod.dispatch_envelope_bytes(
            raw_bytes,
            app_root=tmp_path,
            env_path=env_path,
            port_override=port,
            auto_start=True,
        )
        dispatch_mod._write_secure_file(resp_path, dispatch_mod.wrap_response_payload(resp))
        status, _hdrs, decoded_body = bridge_mod._parse_dispatch_payload(resp_path.read_bytes())
        assert status == 409
        assert json.loads(decoded_body.decode("utf-8"))["detail"]["error_kind"] == "challenge_blocked"
        assert len(seen_reqs) == 1
        assert seen_reqs[0]["auth"] == "Bearer guest-tok-77"
    finally:
        srv.shutdown()
        srv.server_close()


def test_cold_trojan_demo_auto_enqueue_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRMTG_ENABLE_COLD_TROJAN_DEMO", raising=False)
    assert is_cold_trojan_demo_auto_enqueue_enabled() is False
    assert is_cold_trojan_demo_auto_enqueue_enabled({"trojan_demo_auto_enqueue": False}) is False
    assert is_cold_trojan_demo_auto_enqueue_enabled({"trojan_demo_auto_enqueue": True}) is True
    monkeypatch.setenv("CRMTG_ENABLE_COLD_TROJAN_DEMO", "1")
    assert is_cold_trojan_demo_auto_enqueue_enabled() is True
    monkeypatch.setenv("CRMTG_ENABLE_COLD_TROJAN_DEMO", "0")
    assert is_cold_trojan_demo_auto_enqueue_enabled({"trojan_demo_auto_enqueue": True}) is False


def test_maritime_stage_dir_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARITIME_STAGE_DIR", "/data/softugc-x/.stage/")
    fake = _FakeMaritimeAPI()
    br = bridge_mod.MaritimeXBridge(
        computer_id="vm-x-1",
        api_key="maritime-secret-key",
        urlopen_fn=fake,
        retry_delay_s=0.0,
    )
    assert br._stage_dir == "/data/softugc-x/.stage"
