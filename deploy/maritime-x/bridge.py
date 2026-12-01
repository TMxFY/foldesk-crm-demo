#!/usr/bin/env python3
"""Sleep-first HTTP bridge for SoftUGC X Outreach on Maritime Cloud Desktop.

Runs on softugc-v2 (127.0.0.1:8821) without external dependencies.
Provides:
- Zero-wake GET /health (20s cache) and open GET /healthz;
- Deep guest health (GET /health?deep=1) via Maritime /exec;
- Fail-closed Bearer X_SIDECAR_TOKEN auth on all /v1/* endpoints (503/401);
- Secret-safe file staging via Maritime /files (PUT -> chmod 600 -> read & unlink)
  for all requests with non-empty bodies so proxy credentials never enter shell argv;
- Auto-sleep reaper after MARITIME_IDLE_SLEEP_S without interrupting human takeovers;
- Live Viewer human takeover endpoints (/v1/takeover/start, /v1/takeover/complete).
"""
from __future__ import annotations

import base64
import errno
import http.client
import io
import json
import logging
import os
import re
import secrets
import shlex
import signal
import socket
import ssl
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

logger = logging.getLogger("softugc.maritime_x_bridge")

_DEFAULT_MARITIME_BASE = "https://api.maritime.sh"
_DEFAULT_DISPATCH_SCRIPT = "/home/desk/softugc-x/maritime_x_dispatch.py"
_DEFAULT_STAGE_DIR = "/home/desk"
_INLINE_B64_LIMIT = 4096
_REAPER_POLL_S = 5.0
IDLE_SLEEP_SECONDS = max(1.0, float(os.getenv("MARITIME_IDLE_SLEEP_S", "60") or "60"))
_HEALTH_CACHE_TTL_S = max(1.0, float(os.getenv("MARITIME_HEALTH_CACHE_TTL_S", "20") or "20"))
_HEALTH_CACHE: dict[str, Any] = {}
_RESP_BEGIN = "===SOFTUGC_X_RESP_BEGIN==="
_RESP_END = "===SOFTUGC_X_RESP_END==="
_HOP_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "connection",
        "transfer-encoding",
        "accept-encoding",
        "keep-alive",
        "authorization",
    }
)
_RE_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_RE_URL_CREDS = re.compile(r"(https?|socks5h?)://[^:/\s]+:[^@/\s]+@")
_STAGED_RUNNER = (
    "import os,pathlib,subprocess,sys;s,rq,rs=sys.argv[1:4];"
    "\ntry:\n"
    " sys.exit(subprocess.run([sys.executable,s,'file',rq,rs]).returncode)\n"
    "finally:\n"
    " try:\n  os.path.exists(rq) and os.unlink(rq)\n except OSError: pass"
)


class UpstreamDispatchError(RuntimeError):
    """Raised when a pre-action dispatch call fails with a structured HTTP status."""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = int(status)
        self.body = body
        super().__init__(f"Upstream dispatch HTTP {status}")


def _redact_secret(text: str, *extra_secrets: str) -> str:
    """Strip Maritime API keys, sidecar tokens, and embedded proxy passwords from strings."""
    cleaned = str(text or "")
    env_secrets = (
        os.getenv("MARITIME_API_KEY") or "",
        os.getenv("MARITIME_API_TOKEN") or "",
        os.getenv("MARITIME_TOKEN") or "",
        os.getenv("X_SIDECAR_TOKEN") or "",
    )
    for sec in (*env_secrets, *extra_secrets):
        tok = (sec or "").strip()
        if tok:
            cleaned = cleaned.replace(tok, "[redacted]")
    cleaned = _RE_BEARER.sub("Bearer [redacted]", cleaned)
    cleaned = _RE_URL_CREDS.sub(r"\1://[redacted]@", cleaned)
    return cleaned


def _extract_proxy_passwords(raw_body: bytes) -> tuple[str, ...]:
    if not raw_body:
        return ()
    found: list[str] = []
    try:
        parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
    except Exception:
        return ()
    if not isinstance(parsed, dict):
        return ()
    raw_proxy = str(parsed.get("proxy_url") or "").strip()
    if not raw_proxy:
        return ()
    try:
        up = urlparse(raw_proxy if "://" in raw_proxy else f"http://{raw_proxy}")
        if up.password and len(up.password) >= 3:
            found.append(up.password)
    except Exception:
        pass
    return tuple(found)


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, socket.timeout):
        return True
    if isinstance(exc, URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            return _is_timeout_error(reason)
        return "timed out" in str(reason or exc).lower()
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ETIMEDOUT:
        return True
    return "timed out" in str(exc).lower()


def _parse_dispatch_payload(raw_bytes: bytes) -> tuple[int, dict[str, str], bytes]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    chunk = text.split(_RESP_BEGIN, 1)[1].split(_RESP_END, 1)[0].strip() if _RESP_BEGIN in text else text
    if not chunk:
        return 502, {"Content-Type": "application/json"}, b'{"detail":"empty dispatch output"}'
    parsed: Any = None
    for candidate in (chunk, None):
        try:
            raw_json = (
                candidate
                if candidate is not None
                else base64.b64decode(chunk, validate=True).decode("utf-8", errors="replace")
            )
            parsed = json.loads(raw_json)
            break
        except Exception:
            parsed = None
    if isinstance(parsed, dict) and any(k in parsed for k in ("status", "status_code", "body_b64", "body")):
        status = int(parsed.get("status") or parsed.get("status_code") or 200)
        raw_hdrs = parsed.get("headers") if isinstance(parsed.get("headers"), dict) else {}
        headers = {str(k): str(v) for k, v in raw_hdrs.items() if str(k).lower() not in _HOP_HEADERS}
        if isinstance(parsed.get("body_b64"), str) and parsed["body_b64"]:
            body = base64.b64decode(parsed["body_b64"])
        elif "body" in parsed:
            val = parsed["body"]
            body = (
                json.dumps(val, ensure_ascii=False).encode("utf-8")
                if isinstance(val, (dict, list))
                else str(val or "").encode("utf-8")
            )
        else:
            body = b""
        headers.setdefault("Content-Type", "application/json")
        return status, headers, body
    return 200, {"Content-Type": "application/json"}, chunk.encode("utf-8")


class MaritimeXBridge:
    """Sleep-first Maritime desktop bridge for SoftUGC X DM outreach & Live Viewer takeover."""

    def __init__(
        self,
        *,
        computer_id: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        idle_sleep_seconds: float | None = None,
        health_cache_ttl: float = _HEALTH_CACHE_TTL_S,
        dispatch_script: str = _DEFAULT_DISPATCH_SCRIPT,
        stage_dir: str | None = None,
        urlopen_fn: Callable[..., Any] | None = None,
        health_cache: dict[str, Any] | None = None,
        retry_delay_s: float = 1.5,
    ) -> None:
        self._computer_id = computer_id
        self._api_key = api_key
        self._api_base = api_base
        self._idle_sleep_override = idle_sleep_seconds
        self._health_cache_ttl = max(0.0, float(health_cache_ttl))
        self._dispatch_script = dispatch_script
        resolved_stage_dir = (stage_dir if stage_dir is not None else os.getenv("MARITIME_STAGE_DIR") or "")
        self._stage_dir = (resolved_stage_dir or _DEFAULT_STAGE_DIR).rstrip("/") or _DEFAULT_STAGE_DIR
        self._urlopen_fn = urlopen_fn
        self._health_cache = _HEALTH_CACHE if health_cache is None else health_cache
        self._retry_delay_s = max(0.0, float(retry_delay_s))

        self._lock = threading.Lock()
        self._sleep_lock = threading.Lock()
        self._reaper_stop = threading.Event()
        self._exec_sem = threading.Semaphore(1)
        self._inflight_execs = 0
        self._exec_gen = 0
        self._mode_gen = 0
        self._last_mode = ""
        self._last_viewer_token = ""
        self._last_exec_done_mono: float | None = None
        self._wake_required = False
        self._needs_sleep = False
        self._reaper_thread: threading.Thread | None = None

    def _open_url(self, req: Request, *, timeout: float) -> Any:
        if self._urlopen_fn is not None:
            return self._urlopen_fn(req, timeout=timeout)
        ssl_ctx = None
        if req.full_url.startswith("https://"):
            try:
                import certifi  # type: ignore[import-not-found]

                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            except Exception as exc:
                logger.debug("certifi ssl context unavailable: %s", exc)
        return urlopen(req, timeout=timeout, context=ssl_ctx)

    def idle_sleep_seconds(self) -> float:
        if self._idle_sleep_override is not None:
            return max(0.0, float(self._idle_sleep_override))
        raw = (os.getenv("MARITIME_IDLE_SLEEP_S") or "").strip()
        return max(1.0, float(raw)) if raw else IDLE_SLEEP_SECONDS

    def _computer(self) -> str:
        cid = (self._computer_id or os.getenv("MARITIME_COMPUTER_ID") or "").strip()
        if not cid:
            raise RuntimeError("MARITIME_COMPUTER_ID is not configured")
        return cid

    def _token(self) -> str:
        return (
            self._api_key
            or os.getenv("MARITIME_API_KEY")
            or os.getenv("MARITIME_API_TOKEN")
            or os.getenv("MARITIME_TOKEN")
            or ""
        ).strip()

    def _api_url(self, suffix: str) -> str:
        base = (self._api_base or os.getenv("MARITIME_API_BASE") or _DEFAULT_MARITIME_BASE).strip().rstrip("/")
        base = base[:-7] if base.endswith("/api/v1") else base
        return f"{base}/api/v1/computers/{quote(self._computer(), safe='')}{suffix}"

    def _maritime_request(
        self,
        method: str,
        suffix: str,
        *,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        timeout: float = 30.0,
        auth_token: str | None = None,
    ) -> tuple[int, bytes]:
        url = self._api_url(suffix)
        token = auth_token if auth_token is not None else self._token()
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(json_body).encode("utf-8") if json_body is not None else raw_body
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        elif raw_body is not None:
            headers["Content-Type"] = content_type or "application/octet-stream"
        req = Request(url, data=data, headers=headers, method=method.upper())
        try:
            with self._open_url(req, timeout=timeout) as resp:
                return int(getattr(resp, "status", 200)), resp.read()
        except HTTPError as exc:
            err_body = _redact_secret(exc.read().decode("utf-8", errors="replace")[:300], token)
            raise HTTPError(
                url,
                exc.code,
                _redact_secret(str(exc.reason), token),
                exc.headers,
                io.BytesIO(err_body.encode("utf-8")),
            ) from exc
        except URLError as exc:
            raise URLError(_redact_secret(str(exc.reason or exc), token)) from exc

    def _exec_command(
        self,
        command: str,
        *,
        timeout: float | None = None,
        retries: int = 0,
        retry_transport_errors: bool = False,
    ) -> dict[str, Any]:
        eff_t = float(timeout or float(os.getenv("MARITIME_EXEC_TIMEOUT_S", "120") or "120"))
        payload_t = max(10, min(1800, int(eff_t)))
        max_attempts = 1 + max(0, int(retries))
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                _st, raw = self._maritime_request(
                    "POST",
                    "/exec",
                    json_body={"command": command, "timeout": payload_t},
                    timeout=eff_t + 15.0,
                )
                parsed = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                return parsed if isinstance(parsed, dict) else {}
            except HTTPError as exc:
                last_exc = exc
                if exc.code not in (502, 503, 504) or attempt + 1 >= max_attempts:
                    raise
            except (URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
                last_exc = exc
                if not retry_transport_errors or attempt + 1 >= max_attempts:
                    raise
            if self._retry_delay_s > 0:
                time.sleep(self._retry_delay_s * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    def get_health(self, *, deep: bool = False) -> tuple[int, dict[str, Any]]:
        cid = self._computer()
        if deep:
            status, _hdrs, body = self.dispatch_http("GET", "/health", {}, b"")
            try:
                payload = json.loads(body.decode("utf-8", errors="replace"))
            except ValueError:
                payload = {"ok": status == 200}
            out = payload if isinstance(payload, dict) else {"ok": status == 200}
            out.setdefault("ok", status == 200)
            out["maritime_computer_id"] = cid
            out["bridge"] = "softugc-maritime-x-bridge"
            out["deep"] = True
            return status, out

        now = time.monotonic()
        with self._lock:
            mg = self._mode_gen
            if (
                self._health_cache.get("cid") == cid
                and (now - float(self._health_cache.get("ts") or 0.0)) < self._health_cache_ttl
                and isinstance(self._health_cache.get("payload"), dict)
            ):
                return 200, {**self._health_cache["payload"], "cached": True}

        _code, raw = self._maritime_request("GET", "", timeout=20.0)
        data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        vm = (
            data
            if any(k in data for k in ("status", "mode", "errorMessage"))
            else (data.get("computer") or data.get("data") or data)
        )
        vm_status = str(vm.get("status") or "").strip()
        mode = str(vm.get("mode") or "").strip()
        payload = {
            "ok": vm.get("errorMessage") is None,
            "service": "softugc-maritime-x-bridge",
            "maritime_computer_id": cid,
            "vm_status": vm_status,
            "mode": mode,
            "sleeping": vm_status == "sleeping",
            "cached": False,
        }
        with self._lock:
            if self._mode_gen == mg:
                self._last_mode = mode
                if vm_status == "sleeping":
                    self._wake_required = self._needs_sleep = False
            self._health_cache.clear()
            self._health_cache.update({"cid": cid, "ts": time.monotonic(), "payload": dict(payload)})
        return 200, payload

    def sleep_now(self, *, expected_exec_gen: int | None = None) -> bool:
        with self._sleep_lock:
            if expected_exec_gen is not None:
                with self._lock:
                    if self._inflight_execs > 0 or self._exec_gen != expected_exec_gen or self._last_mode == "human":
                        return False
            try:
                self._maritime_request("POST", "/sleep", json_body={}, timeout=60.0)
            except HTTPError as exc:
                if exc.code == 409:
                    with self._lock:
                        self._last_mode, self._wake_required, self._needs_sleep = "human", False, False
                        self._mode_gen += 1
                    return False
                raise
            with self._lock:
                self._wake_required = self._needs_sleep = False
                self._health_cache.clear()
            return True

    def reap_idle_once(self, *, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else float(now_mono)
        idle_limit = self.idle_sleep_seconds()
        with self._lock:
            due = (
                self._inflight_execs == 0
                and (self._needs_sleep or self._wake_required)
                and self._last_mode != "human"
                and self._last_exec_done_mono is not None
                and (now - self._last_exec_done_mono) >= idle_limit
            )
            gen = self._exec_gen
        if not due:
            return False
        try:
            return self.sleep_now(expected_exec_gen=gen)
        except Exception as exc:
            logger.warning("Maritime auto-sleep failed: %s", _redact_secret(str(exc), self._token()))
            return False

    def start_reaper(self, *, interval_s: float = _REAPER_POLL_S) -> threading.Thread:
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return self._reaper_thread
        self._reaper_stop.clear()

        def _loop() -> None:
            while not self._reaper_stop.wait(interval_s):
                try:
                    self.reap_idle_once()
                except Exception as exc:
                    logger.debug("Reaper iteration warning: %s", exc)

        self._reaper_thread = threading.Thread(target=_loop, name="maritime-x-sleep-reaper", daemon=True)
        self._reaper_thread.start()
        return self._reaper_thread

    def stop_reaper(self) -> None:
        self._reaper_stop.set()
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            self._reaper_thread.join(timeout=2.0)

    def dispatch_http(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        upper_m = method.upper()
        is_read = upper_m in ("GET", "HEAD")
        norm_path = path if path.startswith("/") else f"/{path}"
        env = {
            "method": upper_m,
            "path": norm_path,
            "headers": {k: v for k, v in headers.items() if k.lower() not in _HOP_HEADERS},
            "body_b64": base64.b64encode(body).decode("ascii") if body else "",
        }
        env_bytes = json.dumps(env, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        env_b64 = base64.b64encode(env_bytes).decode("ascii")
        retries = 2 if is_read else 0

        with self._sleep_lock:
            with self._lock:
                self._inflight_execs += 1
                self._exec_gen += 1
                self._wake_required = self._needs_sleep = True
                self._health_cache.clear()
        try:
            with self._exec_sem:
                if not body and len(env_b64) <= _INLINE_B64_LIMIT:
                    res = self._exec_command(
                        f"python3 {shlex.quote(self._dispatch_script)} inline {shlex.quote(env_b64)}",
                        retries=retries,
                        retry_transport_errors=is_read,
                    )
                    stdout = str(res.get("stdout") or res.get("output") or "")
                    code = int(
                        res.get("exitCode")
                        if res.get("exitCode") is not None
                        else (res.get("exit_code") or 0)
                    )
                    if code != 0 and _RESP_BEGIN not in stdout:
                        raise RuntimeError(
                            f"maritime_x_dispatch exited {code}: {str(res.get('stderr') or stdout or 'exec failed')[:240]}"
                        )
                    return _parse_dispatch_payload(stdout.encode("utf-8"))
                return self._dispatch_staged(
                    env_bytes,
                    retries=retries,
                    retry_transport_errors=is_read,
                )
        finally:
            with self._lock:
                self._inflight_execs = max(0, self._inflight_execs - 1)
                self._last_exec_done_mono = time.monotonic()

    def _dispatch_staged(
        self,
        envelope_bytes: bytes,
        *,
        retries: int = 0,
        retry_transport_errors: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        jid = uuid.uuid4().hex[:12]
        req_path = f"{self._stage_dir}/xreq_{jid}.json"
        resp_path = f"{self._stage_dir}/xresp_{jid}.json"
        put_status, _ = self._maritime_request(
            "PUT",
            f"/files?path={quote(req_path, safe='')}",
            raw_body=envelope_bytes,
            content_type="application/octet-stream",
            timeout=30.0,
        )
        if put_status not in (200, 201, 204):
            raise RuntimeError(f"Maritime file stage PUT failed with status {put_status}")
        try:
            cmd = (
                f"umask 077 && chmod 600 {shlex.quote(req_path)} 2>/dev/null || true; "
                f"python3 -c {shlex.quote(_STAGED_RUNNER)} {shlex.quote(self._dispatch_script)} "
                f"{shlex.quote(req_path)} {shlex.quote(resp_path)}"
            )
            res = self._exec_command(
                cmd,
                retries=retries,
                retry_transport_errors=retry_transport_errors,
            )
            stdout = str(res.get("stdout") or res.get("output") or "")
            code = int(
                res.get("exitCode")
                if res.get("exitCode") is not None
                else (res.get("exit_code") or 0)
            )
            downloaded = b""
            try:
                get_status, file_bytes = self._maritime_request(
                    "GET",
                    f"/files?path={quote(resp_path, safe='')}",
                    timeout=30.0,
                )
                if get_status == 200 and file_bytes:
                    downloaded = file_bytes
            except HTTPError as exc:
                if exc.code != 404:
                    raise
            if downloaded:
                return _parse_dispatch_payload(downloaded)
            if code != 0 and _RESP_BEGIN not in stdout:
                raise RuntimeError(
                    f"staged maritime_x_dispatch exited {code}: {str(res.get('stderr') or stdout or 'staged exec failed')[:240]}"
                )
            return _parse_dispatch_payload(stdout.encode("utf-8"))
        finally:
            try:
                self._exec_command(
                    f"rm -f {shlex.quote(req_path)} {shlex.quote(resp_path)}",
                    timeout=15.0,
                )
            except Exception as exc:
                logger.debug("Maritime temp cleanup warning: %s", exc)

    def takeover_start(
        self,
        *,
        reason: str = "SoftUGC X Blue login",
        ttl_s: int = 1800,
        open_login_account_id: str | None = None,
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        cid = self._computer()
        open_login_res: dict[str, Any] | None = None
        acc = str(open_login_account_id or "").strip()
        if acc:
            login_body = json.dumps({"proxy_url": proxy_url} if proxy_url else {}).encode("utf-8")
            st, _hdrs, rbody = self.dispatch_http(
                "POST",
                f"/v1/accounts/{quote(acc, safe='')}/open-login",
                {"Content-Type": "application/json"},
                login_body,
            )
            if st >= 400:
                raise UpstreamDispatchError(st, rbody)
            try:
                parsed = json.loads(rbody.decode("utf-8", errors="replace") or "{}")
                open_login_res = parsed if isinstance(parsed, dict) else {"raw": rbody.decode("utf-8", errors="replace")}
            except ValueError:
                open_login_res = {"ok": True}

        _st, raw = self._maritime_request(
            "POST",
            "/viewer",
            json_body={"mode": "control", "ttlS": int(ttl_s), "reason": str(reason)},
            timeout=20.0,
        )
        data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        url = str(data.get("url") or data.get("viewerUrl") or "").strip()
        vtok = (parse_qs(urlparse(url).query).get("t") or parse_qs(urlparse(url).query).get("token") or [""])[0].strip()
        with self._lock:
            self._last_mode = "human"
            self._mode_gen += 1
            self._exec_gen += 1
            self._last_viewer_token = vtok
            self._health_cache.clear()
        return {
            "ok": True,
            "url": url,
            "expiresAt": data.get("expiresAt") or data.get("expires_at"),
            "mode": str(data.get("mode") or "control"),
            "maritime_computer_id": cid,
            "open_login": open_login_res,
        }

    def takeover_complete(self, *, success: bool = True, note: str = "") -> dict[str, Any]:
        with self._lock:
            vtok = self._last_viewer_token
        _st, raw = self._maritime_request(
            "POST",
            "/takeover/complete",
            json_body={"success": bool(success), "note": str(note)},
            timeout=20.0,
            auth_token=vtok or None,
        )
        data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        with self._lock:
            self._last_mode = "agent"
            self._last_viewer_token = ""
            self._last_exec_done_mono = time.monotonic()
            self._mode_gen += 1
            self._wake_required = self._needs_sleep = True
            self._health_cache.clear()
        out = {k: v for k, v in data.items() if k != "screenshot"} if isinstance(data, dict) else {}
        return {
            "ok": True,
            "has_screenshot": bool(isinstance(data, dict) and data.get("screenshot")),
            "maritime_computer_id": self._computer(),
            **out,
        }


def create_server(
    host: str = "127.0.0.1",
    port: int = 8821,
    *,
    bridge: MaritimeXBridge | None = None,
    required_token: str | None = None,
) -> ThreadingHTTPServer:
    active_bridge = bridge or MaritimeXBridge()

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.info("%s - %s", self.address_string(), fmt % args)

        def _send(self, code: int, headers: dict[str, str], body: bytes) -> None:
            self.close_connection = True
            try:
                self.send_response(code)
                for k, v in headers.items():
                    if k.lower() not in _HOP_HEADERS and k.lower() != "content-length":
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError) as exc:
                logger.debug("Client disconnected during response write: %s", exc)

        def _handle(self, method: str) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            cl_hdr = self.headers.get("Content-Length") or "0"
            n = int(cl_hdr) if cl_hdr.isdigit() else 0
            body = self.rfile.read(n) if (method in ("POST", "PUT", "PATCH") and n > 0) else b""
            send_json = lambda c, p: self._send(
                c,
                {"Content-Type": "application/json"},
                json.dumps(p, ensure_ascii=False).encode("utf-8"),
            )

            expected_token = (
                required_token
                if required_token is not None
                else (os.getenv("X_SIDECAR_TOKEN") or "")
            ).strip()
            is_open_health = method == "GET" and parsed.path in ("/healthz", "/health")
            if not is_open_health:
                if not expected_token:
                    send_json(503, {"detail": "X_SIDECAR_TOKEN is not configured (fail-closed)"})
                    return
                auth_hdr = (self.headers.get("Authorization") or "").strip()
                presented = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
                if not presented or not secrets.compare_digest(presented, expected_token):
                    send_json(401, {"detail": "Missing or invalid Bearer token"})
                    return

            extra_secrets = (active_bridge._token(), expected_token, *_extract_proxy_passwords(body))
            try:
                if method == "GET" and parsed.path == "/healthz":
                    send_json(200, {"ok": True, "service": "softugc-maritime-x-bridge"})
                elif method == "GET" and parsed.path == "/health":
                    deep = (qs.get("deep") or [""])[0].strip().lower() in ("1", "true", "yes")
                    send_json(*active_bridge.get_health(deep=deep))
                elif method == "POST" and parsed.path == "/v1/takeover/start":
                    req = json.loads(body.decode("utf-8")) if body else {}
                    if not isinstance(req, dict):
                        send_json(400, {"detail": "Invalid JSON body"})
                        return
                    send_json(
                        200,
                        active_bridge.takeover_start(
                            reason=str(req.get("reason") or "SoftUGC X Blue login"),
                            ttl_s=int(req.get("ttlS") or req.get("ttl_s") or 1800),
                            open_login_account_id=(
                                str(req.get("open_login_account_id") or "").strip() or None
                            ),
                            proxy_url=(str(req.get("proxy_url") or "").strip() or None),
                        ),
                    )
                elif method == "POST" and parsed.path == "/v1/takeover/complete":
                    req = json.loads(body.decode("utf-8")) if body else {}
                    if not isinstance(req, dict):
                        send_json(400, {"detail": "Invalid JSON body"})
                        return
                    send_json(
                        200,
                        active_bridge.takeover_complete(
                            success=bool(req.get("success", True)),
                            note=str(req.get("note") or ""),
                        ),
                    )
                elif method == "POST" and parsed.path == "/v1/sleep":
                    send_json(200, {"ok": True, "slept": active_bridge.sleep_now()})
                else:
                    self._send(
                        *active_bridge.dispatch_http(
                            method,
                            self.path,
                            {k: v for k, v in self.headers.items()},
                            body,
                        )
                    )
            except UpstreamDispatchError as exc:
                cleaned_body = _redact_secret(
                    exc.body.decode("utf-8", errors="replace"),
                    *extra_secrets,
                ).encode("utf-8")
                self._send(exc.status, {"Content-Type": "application/json"}, cleaned_body)
            except ValueError as exc:
                send_json(400, {"detail": _redact_secret(str(exc), *extra_secrets)})
            except HTTPError as exc:
                upstream_body = ""
                try:
                    upstream_body = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    upstream_body = str(exc.reason)
                send_json(
                    502,
                    {"detail": _redact_secret(f"Maritime HTTP {exc.code}: {upstream_body}", *extra_secrets)},
                )
            except Exception as exc:
                if _is_timeout_error(exc):
                    send_json(504, {"detail": "Maritime upstream timed out"})
                else:
                    send_json(502, {"detail": _redact_secret(str(exc), *extra_secrets)})

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

        def do_PATCH(self) -> None:
            self._handle("PATCH")

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _Server((host, int(port)), _Handler)
    srv.bridge = active_bridge  # type: ignore[attr-defined]
    return srv


def main() -> None:
    logging.basicConfig(
        level=os.getenv("MARITIME_BRIDGE_LOG", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    bridge = MaritimeXBridge()
    bridge.start_reaper()
    host = (os.getenv("MARITIME_BRIDGE_HOST") or os.getenv("BIND_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("MARITIME_BRIDGE_PORT") or os.getenv("BIND_PORT") or "8821")
    srv = create_server(host, port, bridge=bridge)
    signal.signal(
        signal.SIGTERM,
        lambda *_: (bridge.stop_reaper(), threading.Thread(target=srv.shutdown, daemon=True).start()),
    )
    signal.signal(
        signal.SIGINT,
        lambda *_: (bridge.stop_reaper(), threading.Thread(target=srv.shutdown, daemon=True).start()),
    )
    try:
        srv.serve_forever()
    finally:
        bridge.stop_reaper()
        srv.server_close()


if __name__ == "__main__":
    main()
