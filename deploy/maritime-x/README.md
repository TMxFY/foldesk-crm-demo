# SoftUGC Maritime X Sidecar Bridge (`softugc-v2` <-> Maritime Cloud Desktop)

Sleep-first HTTP bridge connecting `crmtg` (`X_SIDECAR_URL=http://127.0.0.1:8821`) on `softugc-v2` to the dedicated Linux desktop X browser on Maritime VM (`danya-korzh-x-desk`), replacing the local Docker sidecar.

## Architecture
- **`softugc-v2` (`crmtg-maritime-x-bridge.service` -> `127.0.0.1:8821`):**
  - Open zero-wake `GET /healthz` and `GET /health` (20s cache against `GET /api/v1/computers/{id}`).
  - Deep health `GET /health?deep=1` dispatches inside Maritime desktop.
  - All `/v1/*` routes enforce fail-closed `Authorization: Bearer $X_SIDECAR_TOKEN` (`503` if unconfigured, `401` if invalid).
  - Non-empty request bodies (`POST /v1/dm/send`, `POST /v1/dm/poll-replies`, `POST /v1/accounts/{id}/open-login`) are staged via Maritime `PUT /files` (`chmod 600` + immediate guest `unlink`) so `NodeMaven` proxy passwords and DM payloads never appear in shell argv.
  - Auto-sleep reaper invokes `POST /sleep` after `MARITIME_IDLE_SLEEP_S` (default `60s`) idle without interrupting `human` Live Viewer takeover sessions.
- **Maritime Linux VM (`/home/desk/softugc-x/`):**
  - `maritime_x_dispatch.py` detects the live X11 `DISPLAY`, auto-starts local `uvicorn app.main:create_app` on `127.0.0.1:8821` if needed, injects `X_SIDECAR_TOKEN` from `.env`, and forwards requests to headed Chromium (`deploy/x-sidecar/app/`).

## Manual X Blue Login (Maritime Live Viewer)
```bash
# Open x_blue_1 login page in Chromium on Maritime desktop & mint 30-min control URL
curl -fsS -X POST http://127.0.0.1:8821/v1/takeover/start \
  -H "Authorization: Bearer $X_SIDECAR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"reason":"SoftUGC X Blue login","ttl_s":1800,"open_login_account_id":"x_blue_1"}'

# After completing login in Live Viewer browser, return VM to agent mode
curl -fsS -X POST http://127.0.0.1:8821/v1/takeover/complete \
  -H "Authorization: Bearer $X_SIDECAR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"success":true,"note":"Logged into X Blue"}'
```
