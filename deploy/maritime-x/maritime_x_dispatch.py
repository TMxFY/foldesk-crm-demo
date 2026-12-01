#!/usr/bin/env python3
"""Guest dispatcher executed inside Maritime Cloud Desktop for SoftUGC X sidecar.

Reads an HTTP request envelope (inline base64 or staged JSON file), ensures the
local X sidecar (uvicorn app.main:create_app) is running on 127.0.0.1:8821 on
the live Maritime X11 display, injects Authorization: Bearer from .env, forwards
the request, and returns the exact HTTP status/headers/body wrapped in markers.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

_RESP_BEGIN = "===SOFTUGC_X_RESP_BEGIN==="
_RESP_END = "===SOFTUGC_X_RESP_END==="
_DEFAULT_APP_ROOT = "/home/desk/softugc-x"
_DEFAULT_ENV_PATH = "/home/desk/softugc-x/.env"
_DEFAULT_PORT = 8821
_DEFAULT_STARTUP_TIMEOUT_S = 20.0
_HOP_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "connection",
        "transfer-encoding",
        "accept-encoding",
        "keep-alive",
    }
)


def load_env_file(env_path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a .env file without shell evaluation."""
    env: dict[str, str] = {}
    if not env_path.is_file():
        return env
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        clean_key = key.strip()
        clean_val = val.strip()
        if len(clean_val) >= 2 and (
            (clean_val[0] == clean_val[-1] == '"')
            or (clean_val[0] == clean_val[-1] == "'")
        ):
            clean_val = clean_val[1:-1]
        if clean_key:
            env[clean_key] = clean_val
    return env


def detect_display(
    configured_display: str | None = None,
    *,
    x11_unix_dir: Path = Path("/tmp/.X11-unix"),
) -> str:
    """Detect the active X11 display (preferring configured DISPLAY, then :0, :1, :99)."""
    available: list[str] = []
    if x11_unix_dir.is_dir():
        for entry in sorted(x11_unix_dir.iterdir()):
            if entry.name.startswith("X") and entry.name[1:].isdigit():
                available.append(f":{entry.name[1:]}")

    cfg = str(configured_display or "").strip()
    if cfg and (not available or cfg in available):
        return cfg
    for pref in (":0", ":1", ":99"):
        if pref in available:
            return pref
    if available:
        return available[0]
    return cfg or ":99"


def _detect_xauthority(env_map: dict[str, str]) -> str | None:
    explicit = (env_map.get("XAUTHORITY") or os.environ.get("XAUTHORITY") or "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    for cand in (
        Path.home() / ".Xauthority",
        Path("/home/desk/.Xauthority"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _probe_healthz(port: int, *, timeout: float = 1.0) -> bool:
    req = Request(f"http://127.0.0.1:{int(port)}/healthz", method="GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)) == 200
    except Exception:
        return False


def ensure_local_sidecar_running(
    env_map: dict[str, str],
    *,
    app_root: Path,
    port: int = _DEFAULT_PORT,
    startup_timeout_s: float = _DEFAULT_STARTUP_TIMEOUT_S,
) -> None:
    """Ensure local FastAPI X sidecar is alive on 127.0.0.1:{port} with live DISPLAY."""
    if _probe_healthz(port, timeout=1.0):
        return

    venv_py = app_root / ".venv" / "bin" / "python"
    py_bin = str(venv_py if venv_py.is_file() else Path(sys.executable))
    child_env = os.environ.copy()
    child_env.update(env_map)
    child_env["DISPLAY"] = detect_display(child_env.get("DISPLAY"))
    xauth = _detect_xauthority(child_env)
    if xauth:
        child_env["XAUTHORITY"] = xauth
    child_env.setdefault("X_BROWSER_PROFILES_DIR", str(app_root / "profiles"))

    log_path = app_root / "sidecar.log"
    app_root.mkdir(parents=True, exist_ok=True)
    cmd = [
        py_bin,
        "-m",
        "uvicorn",
        "app.main:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(int(port)),
        "--workers",
        "1",
    ]
    with log_path.open("ab") as log_fh:
        subprocess.Popen(
            cmd,
            cwd=str(app_root),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    deadline = time.monotonic() + float(startup_timeout_s)
    while time.monotonic() < deadline:
        if _probe_healthz(port, timeout=1.0):
            return
        time.sleep(0.3)

    tail = ""
    if log_path.is_file():
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-400:]
        except OSError:
            tail = ""
    raise RuntimeError(f"Local X sidecar failed to become healthy on 127.0.0.1:{port}: {tail}")


def forward_envelope(
    envelope: dict[str, Any],
    *,
    port: int,
    sidecar_token: str = "",
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Forward one HTTP envelope to local X sidecar and return response envelope."""
    method = str(envelope.get("method") or "GET").upper()
    path = str(envelope.get("path") or "/health")
    if not path.startswith("/"):
        path = f"/{path}"
    raw_headers = envelope.get("headers") if isinstance(envelope.get("headers"), dict) else {}
    headers = {
        str(k): str(v)
        for k, v in raw_headers.items()
        if str(k).lower() not in _HOP_HEADERS and str(k).lower() != "authorization"
    }
    if path.startswith("/v1/") and sidecar_token:
        headers["Authorization"] = f"Bearer {sidecar_token}"

    raw_b64 = str(envelope.get("body_b64") or "").strip()
    body = base64.b64decode(raw_b64) if raw_b64 else None
    if body is not None:
        headers.setdefault("Content-Type", "application/json")

    req = Request(f"http://127.0.0.1:{int(port)}{path}", data=body, headers=headers, method=method)
    try:
        with urlopen(req, timeout=float(timeout_s)) as resp:
            status = int(getattr(resp, "status", 200))
            resp_hdrs = {
                str(k): str(v)
                for k, v in getattr(resp, "headers", {}).items()
                if str(k).lower() not in _HOP_HEADERS
            }
            resp_body = resp.read()
    except HTTPError as exc:
        status = int(exc.code)
        resp_hdrs = {
            str(k): str(v)
            for k, v in (exc.headers.items() if exc.headers is not None else ())
            if str(k).lower() not in _HOP_HEADERS
        }
        resp_body = exc.read() if getattr(exc, "fp", None) is not None else b""
    except URLError as exc:
        status = 502
        resp_hdrs = {"Content-Type": "application/json"}
        resp_body = json.dumps({"detail": f"Sidecar unreachable: {exc.reason or exc}"}).encode("utf-8")

    return {
        "status": status,
        "headers": resp_hdrs,
        "body_b64": base64.b64encode(resp_body).decode("ascii") if resp_body else "",
    }


def wrap_response_payload(resp_envelope: dict[str, Any]) -> str:
    encoded = json.dumps(resp_envelope, separators=(",", ":"), ensure_ascii=False)
    return f"{_RESP_BEGIN}\n{encoded}\n{_RESP_END}\n"


def _write_secure_file(path: Path, text: str) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def dispatch_envelope_bytes(
    raw_envelope_bytes: bytes,
    *,
    app_root: Path | None = None,
    env_path: Path | None = None,
    port_override: int | None = None,
    auto_start: bool = True,
) -> dict[str, Any]:
    resolved_root = app_root or Path(os.environ.get("SOFTUGC_X_APP_ROOT") or _DEFAULT_APP_ROOT)
    resolved_env = env_path or Path(os.environ.get("SOFTUGC_X_ENV_PATH") or _DEFAULT_ENV_PATH)
    env_map = load_env_file(resolved_env)
    port = int(port_override or env_map.get("X_SIDECAR_PORT") or os.environ.get("X_SIDECAR_PORT") or _DEFAULT_PORT)
    token = (env_map.get("X_SIDECAR_TOKEN") or os.environ.get("X_SIDECAR_TOKEN") or "").strip()

    if auto_start:
        ensure_local_sidecar_running(env_map, app_root=resolved_root, port=port)

    envelope = json.loads(raw_envelope_bytes.decode("utf-8"))
    if not isinstance(envelope, dict):
        raise ValueError("Dispatch envelope must be a JSON object")
    return forward_envelope(envelope, port=port, sidecar_token=token)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        sys.stderr.write("Usage: maritime_x_dispatch.py (inline <b64> | file <req_path> <resp_path>)\n")
        return 2

    mode = args[0]
    if mode == "inline" and len(args) >= 2:
        raw_bytes = base64.b64decode(args[1])
        resp = dispatch_envelope_bytes(raw_bytes)
        sys.stdout.write(wrap_response_payload(resp))
        return 0

    if mode == "file" and len(args) >= 3:
        req_path = Path(args[1])
        resp_path = Path(args[2])
        try:
            raw_bytes = req_path.read_bytes()
        finally:
            try:
                if req_path.exists():
                    req_path.unlink()
            except OSError:
                pass
        resp = dispatch_envelope_bytes(raw_bytes)
        _write_secure_file(resp_path, wrap_response_payload(resp))
        sys.stdout.write('{"ok":true}\n')
        return 0

    sys.stderr.write("Invalid arguments for maritime_x_dispatch.py\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
