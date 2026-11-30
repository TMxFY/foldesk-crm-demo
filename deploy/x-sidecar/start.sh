#!/usr/bin/env bash
set -euo pipefail

export DISPLAY="${DISPLAY:-:99}"
DISPLAY_NUM="${DISPLAY#:}"
DISPLAY_NUM="${DISPLAY_NUM%%.*}"
X_SOCKET="/tmp/.X11-unix/X${DISPLAY_NUM}"
NOVNC_BIND_HOST="${NOVNC_BIND_HOST:-127.0.0.1}"
X_SIDECAR_HOST="${X_SIDECAR_HOST:-0.0.0.0}"
X_SIDECAR_PORT="${X_SIDECAR_PORT:-8821}"

PIDS=()
UVICORN_PID=""

cleanup() {
    trap - EXIT TERM INT
    rm -f /tmp/.novnc.passwd 2>/dev/null || true
    if [ "${#PIDS[@]}" -gt 0 ]; then
        for pid in "${PIDS[@]}"; do
            if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
                kill -TERM "$pid" 2>/dev/null || true
            fi
        done
        for pid in "${PIDS[@]}"; do
            if [ -n "$pid" ]; then
                wait "$pid" 2>/dev/null || true
            fi
        done
    fi
}
trap cleanup EXIT
trap 'cleanup; exit 143' TERM
trap 'cleanup; exit 130' INT

rm -f "/tmp/.X${DISPLAY_NUM}-lock" "$X_SOCKET" 2>/dev/null || true

Xvfb "$DISPLAY" -screen 0 1280x800x24 -nolisten tcp -ac >/tmp/xvfb.log 2>&1 &
PIDS+=("$!")

for _ in $(seq 1 50); do
    if [ -S "$X_SOCKET" ]; then
        break
    fi
    sleep 0.1
done

if [ ! -S "$X_SOCKET" ]; then
    echo "Xvfb failed to open $X_SOCKET" >&2
    exit 1
fi

fluxbox >/tmp/fluxbox.log 2>&1 &
PIDS+=("$!")

X11VNC_ARGS=(-display "$DISPLAY" -forever -shared -listen 127.0.0.1 -rfbport 5900)
if [ -n "${X_NOVNC_PASSWORD:-}" ]; then
    (
        umask 077
        x11vnc -storepasswd "${X_NOVNC_PASSWORD}" /tmp/.novnc.passwd >/dev/null 2>&1
    )
    chmod 0600 /tmp/.novnc.passwd
    X11VNC_ARGS+=(-rfbauth /tmp/.novnc.passwd)
else
    X11VNC_ARGS+=(-nopw)
fi

x11vnc "${X11VNC_ARGS[@]}" >/tmp/x11vnc.log 2>&1 &
PIDS+=("$!")

websockify --web=/usr/share/novnc "${NOVNC_BIND_HOST}:6080" 127.0.0.1:5900 >/tmp/novnc.log 2>&1 &
PIDS+=("$!")

uvicorn app.main:create_app \
    --factory \
    --host "$X_SIDECAR_HOST" \
    --port "$X_SIDECAR_PORT" \
    --workers 1 \
    --proxy-headers \
    --forwarded-allow-ips "127.0.0.1" &
UVICORN_PID="$!"
PIDS+=("$UVICORN_PID")

EXIT_CODE=0
wait "$UVICORN_PID" || EXIT_CODE=$?
exit "$EXIT_CODE"
