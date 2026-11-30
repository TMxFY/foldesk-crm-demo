# SoftUGC Maritime X Outreach Sidecar (`Xvfb + Headed Chromium + noVNC`)

Выделенный stateless-контейнер для X (Twitter) DM на Maritime VM — построен 1-в-1 по канону `SOFTUGC/deploy/magos-sidecar/`:

- **Headed Chromium под `Xvfb`** (`headless=False`, `--disable-blink-features=AutomationControlled`) — без headless-детекта на Linux VPS.
- **Персистентный `.browser-profiles/{account_id}`** + 1:1 sticky `NodeMaven` прокси на каждый X Blue аккаунт.
- **Ручной логин 1 раз через `noVNC` (`127.0.0.1:6080`)** по SSH-туннелю; **0 обходов капч/Cloudflare/Arkose** — при челлендже/разлогине сразу возвращает `HTTP 409 session_expired` и стопает только этот аккаунт.
- **0 локальных SQLite/JSON баз** — очередь, лимиты (`<= 15 DM/акк/день`, `<= 50 DM/день`), Global Reply-Stop и RP100 живут в `crmtg`.

## Запуск на Maritime VM (1 команда)

```bash
cd deploy/x-sidecar
X_SIDECAR_TOKEN="<сгенерированный-токен>" X_NOVNC_PASSWORD="<пароль-novnc>" docker compose up -d --build
```

## Одноразовый логин в 3 X Blue аккаунта через noVNC

```bash
ssh -N -L 6080:127.0.0.1:6080 <maritime-host>
# Открой http://127.0.0.1:6080/vnc.html и войди в каждый профиль:
curl -s -X POST http://127.0.0.1:8821/v1/accounts/x_blue_1/open-login \
  -H "Authorization: Bearer $X_SIDECAR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"proxy_url":"http://user:pass@gate.nodemaven.com:8080"}'
```

## Подключение к `crmtg` (`softugc-v2`)

В `/opt/crmtg/.env`:
```env
X_SIDECAR_URL=http://<maritime-private-or-tunnel>:8821
X_SIDECAR_TOKEN=<тот-же-токен>
```

После этого `crmtg` отправляет DM строго через Maritime `x-sidecar` (локальный headless Playwright выключен по умолчанию), а `x-sidecar` репортит `sent / replied / session_expired` на `POST /api/x-dm/report`.
