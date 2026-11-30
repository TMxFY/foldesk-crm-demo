# SoftUGC Maritime X Outreach Sidecar (`Xvfb + Headed Chromium + noVNC`)

Выделенный stateless-контейнер для X (Twitter) DM на **Maritime VM**, построенный 1-в-1 по канону `SOFTUGC/deploy/magos-sidecar/`. Используется в декабрьской 3-канальной конфигурации (`TG + WA non-US + X Blue`), заменяя небезопасный локальный `headless=True` Playwright на `softugc-v2`.

## Архитектура и жёсткие инварианты

- **Headed Chromium под `Xvfb` (`1280x800x24`):** запуск строго `headless=False`, `--disable-blink-features=AutomationControlled`, `--enable-automation` исключён — нет headless-детекта на Linux VPS.
- **Персистентные профили + 1:1 sticky прокси:** каждый X Blue аккаунт живёт в изолированном каталоге `./profiles/{account_id}` (`/app/.browser-profiles/{account_id}`, защита от path traversal) со своим уникальным sticky-прокси `NodeMaven`.
- **Одноразовый ручной логин через loopback `noVNC` (`127.0.0.1:6080`):** вход и 2FA выполняются человеком по SSH-туннелю; **0 обходов CAPTCHA / Cloudflare Turnstile / Arkose FunCaptcha** (нет `2captcha`/`capsolver`/`playwright_stealth`). При челлендже или разлогине сайдкар сразу возвращает `HTTP 409` (`session_expired` / `challenge_blocked`), и `crmtg` ставит на паузу только этот аккаунт, пока остальные 2 продолжают отправку.
- **0 локальных SQLite/JSON баз:** очередь кандидатов, лимиты (`<= 15 DM/акк/день`, `<= 50 DM/день` суммарно, Poisson jitter), `Global Reply-Stop` (`TG + WA + X`) и аналитика `RP100` хранятся исключительно в `crmtg`.
- **Безопасность контейнера и сети:** не-root `USER softugc` (`uid/gid 10001`), порты привязаны строго к `127.0.0.1:8821` (HTTP API) и `127.0.0.1:6080` (noVNC; внутри контейнера `x11vnc` слушает `127.0.0.1:5900`), fail-closed `X_SIDECAR_TOKEN` (`503` если не задан, `401` при неверном Bearer), `redact_secrets` на все логи/ошибки, Sacred Rule 1 (строго **SoftUGC**).
- **Устойчивость:** `AdaptiveRateLimiter` на 429/лимиты + мягкий рестарт Chromium-контекста (в тихом окне `03:30 UTC`, при RSS `> 1.5 GiB` или вручную через `POST /v1/browser/restart`) с сохранением `.browser-profiles` на диске.

---

## Переменные окружения (`deploy/x-sidecar/docker-compose.yml`)

| Переменная | Обязательна | По умолчанию | Назначение |
|---|---|---|---|
| `X_SIDECAR_TOKEN` | **Да** | — | Секретный Bearer-токен для всех `/v1/*` эндпоинтов и колбэков в `crmtg` (fail-closed `503` если пусто) |
| `X_NOVNC_PASSWORD` | Рекомендуется | пусто | Пароль VNC (`x11vnc -rfbauth`) для ручного входа через `noVNC` |
| `CRMTG_REPORT_URL` | Для авто-стопа | пусто | URL колбэка в `crmtg` (например, `https://crm.softugc.com/api/x-dm/report`) для событий `sent` / `replied` / `session_expired` / `challenge_blocked` |
| `X_BASE_URL` | Нет | `https://x.com` | Базовый URL X |
| `X_BROWSER_PROFILES_DIR` | Нет | `/app/.browser-profiles` | Корень персистентных Chromium-профилей внутри контейнера |

---

## 1. Сборка и запуск Docker на Maritime VM

На Maritime VM перейди в каталог `deploy/x-sidecar/`, сгенерируй секреты и подними контейнер:

```bash
cd /opt/crmtg/deploy/x-sidecar   # или путь к репозиторию на Maritime VM

# Генерация секретов (сохрани в .env с правами 600, в git не коммить!)
cat > .env <<EOF
X_SIDECAR_TOKEN=$(openssl rand -hex 32)
X_NOVNC_PASSWORD=$(openssl rand -base64 18)
CRMTG_REPORT_URL=https://crm.softugc.com/api/x-dm/report
EOF
chmod 600 .env

# Сборка и запуск
docker compose --env-file .env up -d --build
```

Проверка здоровья и привязки к loopback:

```bash
docker ps --filter name=softugc-x-sidecar
curl -fsS http://127.0.0.1:8821/healthz
curl -fsS http://127.0.0.1:8821/health
```

Ожидаемый ответ `/health`: `{"ok": true, "service": "softugc-x-sidecar", "display": ":99", "profiles_dir": "/app/.browser-profiles", "accounts": {}}`.

---

## 2. Одноразовый логин 3 X Blue аккаунтов через SSH-туннель `noVNC`

> **Правило 1:1 прокси:** каждый из 3 X Blue аккаунтов (`x_blue_1`, `x_blue_2`, `x_blue_3`) обязан использовать **собственный уникальный sticky-прокси NodeMaven** (разные `session-...` идентификаторы). Повторное использование одного прокси на двух аккаунтах блокируется валидатором `crmtg`.

1. На локальной машине (Mac) открой SSH-туннель на `noVNC` (`6080`) и API (`8821`) Maritime VM:

```bash
ssh -N -L 6080:127.0.0.1:6080 -L 8821:127.0.0.1:8821 <maritime-host>
```

2. Открой в локальном браузере **`http://127.0.0.1:6080/vnc.html`**, нажми **Connect** и введи `X_NOVNC_PASSWORD`.
3. По очереди открой страницу входа X для каждого из 3 аккаунтов, подставив его уникальный 1:1 `NodeMaven` прокси (`http://user:pass@host:port`, `socks5://...` или `host:port:user:pass`):

```bash
export X_SIDECAR_TOKEN="<токен-из-.env>"

# Аккаунт 1
curl -fsS -X POST http://127.0.0.1:8821/v1/accounts/x_blue_1/open-login \
  -H "Authorization: Bearer $X_SIDECAR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"proxy_url":"http://<nm_user>-country-us-session-xblue1:<nm_pass>@gate.nodemaven.com:8080"}'

# После входа + 2FA в noVNC для x_blue_1 повтори для x_blue_2 и x_blue_3:
curl -fsS -X POST http://127.0.0.1:8821/v1/accounts/x_blue_2/open-login \
  -H "Authorization: Bearer $X_SIDECAR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"proxy_url":"http://<nm_user>-country-gb-session-xblue2:<nm_pass>@gate.nodemaven.com:8080"}'

curl -fsS -X POST http://127.0.0.1:8821/v1/accounts/x_blue_3/open-login \
  -H "Authorization: Bearer $X_SIDECAR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"proxy_url":"http://<nm_user>-country-de-session-xblue3:<nm_pass>@gate.nodemaven.com:8080"}'
```

4. В окне `noVNC` пройди стандартный вход X (логин, пароль, 2FA/TOTP, при необходимости ручную проверку) и убедись, что открылась домашняя лента (`https://x.com/home`). Сессия автоматически сохранится в `./profiles/x_blue_{1,2,3}` на диске.
5. Закрой SSH-туннель `noVNC` (`Ctrl+C`), когда все 3 профиля авторизованы.

---

## 3. HTTP API: отправка DM (`POST /v1/dm/send`) и сбор ответов (`POST /v1/dm/poll-replies`)

Все `/v1/*` эндпоинты требуют заголовок `Authorization: Bearer $X_SIDECAR_TOKEN`. (`/healthz` и `/health` открыты для Docker/мониторинга.)

### `POST /v1/dm/send` — Pre-warm + отправка DM

Открывает профиль получателя `https://x.com/{x_handle}`, проверяет отсутствие разлогина/челленджа, при `pre_warm.enabled=true` и `like_latest_post=true` ставит лайк свежему посту, отправляет сообщение и (если задан `CRMTG_REPORT_URL`) репортит исход в `crmtg`.

```bash
curl -fsS -X POST http://127.0.0.1:8821/v1/dm/send \
  -H "Authorization: Bearer $X_SIDECAR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "account_id": "x_blue_1",
    "x_handle": "target_founder",
    "dm_text": "Hey Alex — noticed your ad creative has been running 28d. Curious if you are testing AI UGC variations in-house yet?",
    "proxy_url": "http://<nm_user>-country-us-session-xblue1:<nm_pass>@gate.nodemaven.com:8080",
    "x_blue": true,
    "pre_warm": {
      "enabled": true,
      "like_latest_post": true
    }
  }'
```

Коды ответа:
- **`200 OK`:** `{"ok": true, "delivered": true, "account_id": "x_blue_1", "x_handle": "target_founder", "pre_warm_liked": true, "session_status": "authenticated", "message_id": "xsidecar:target_founder:..."}`
- **`400 Bad Request`:** невалидный `account_id`/`x_handle`/`proxy_url` или нарушение Sacred Rule 1 (упоминание устаревшего бренда).
- **`401` / `503`:** неверный токен или не задан `X_SIDECAR_TOKEN` (fail-closed) / недоступен Chromium.
- **`409 Conflict`:** `{"detail": {"error_kind": "session_expired" | "challenge_blocked", "session_status": "...", "detail": "..."}}` — сработала защита X/Cloudflare/Arkose или слетела сессия. **Никакого авто-обхода капч:** `crmtg` немедленно ставит `x_blue_1` на паузу (`skipped_session_expired`), остальные аккаунты работают штатно. Восстановление: открыть `noVNC` → залогиниться вручную.

### `POST /v1/dm/poll-replies` — Поллинг входящих ответов для `Global Reply-Stop`

Открывает `https://x.com/messages` в headed-контексте аккаунта, парсит входящие/непрочитанные треды (валидация хендлов, дедупликация, сниппет `<= 280` символов) и при наличии `CRMTG_REPORT_URL` отправляет `{"event": "replied", "account_id": "...", "x_handle": "...", "snippet": "..."}` на `POST /api/x-dm/report` в `crmtg`, что мгновенно запускает **`Global Reply-Stop`** по всем каналам (`TG + WA + X`).

```bash
curl -fsS -X POST http://127.0.0.1:8821/v1/dm/poll-replies \
  -H "Authorization: Bearer $X_SIDECAR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "account_id": "x_blue_1",
    "known_handles": ["target_founder"]
  }'
```

- При разлогине или челлендже на `/messages` также возвращает fail-closed `HTTP 409` (`session_expired` / `challenge_blocked`) без обхода капч.
- `POST /v1/browser/restart` (`{"account_id": "x_blue_1"}` или `{}` для всех) — мягкий перезапуск Chromium-контекста с сохранением `.browser-profiles`.

---

## 4. Подключение `X_SIDECAR_URL` и `X_SIDECAR_TOKEN` на `softugc-v2` (`crmtg`)

Порт `8821` на Maritime VM привязан строго к `127.0.0.1` и **не должен открываться в публичный интернет**.

1. Настрой приватный транспорт между `softugc-v2` (`5.183.35.229`) и Maritime VM — один из двух вариантов:
   - **Вариант A (рекомендуемый):** приватная сеть WireGuard / Tailscale (обратный прокси на приватный IP Maritime VM → `127.0.0.1:8821`).
   - **Вариант B:** постоянный SSH-туннель с `softugc-v2` на Maritime VM (`autossh` / systemd-юнит):
     ```bash
     ssh -f -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
       -L 127.0.0.1:8821:127.0.0.1:8821 <maritime-host>
     ```
2. Добавь в `/opt/crmtg/.env` на `softugc-v2`:
   ```env
   X_SIDECAR_URL=http://127.0.0.1:8821          # или http://<maritime-private-ip>:8821
   X_SIDECAR_TOKEN=<тот-же-секретный-токен>
   # CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT НЕ задаём (локальный headless Playwright выключен)
   ```
3. Перезапусти сервис и проверь связку:
   ```bash
   systemctl restart crmtg.service
   # Проверка подключения до сайдкара:
   curl -fsS "$X_SIDECAR_URL/health"
   # Проверка Rule 5 dry-run превью очереди X DM (до реальной отправки):
   curl -fsS -X POST http://127.0.0.1:18084/api/x-dm/preview \
     -H "Authorization: Bearer $MCP_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"limit": 5}'
   ```

### Обратные отчёты (`POST /api/x-dm/report` в `crmtg`)

`crmtg` принимает отчёты от Maritime `x-sidecar` на `POST /api/x-dm/report` с авторизацией `Authorization: Bearer $X_SIDECAR_TOKEN` (или HMAC-заголовком `X-Sidecar-Signature: sha256=<hex>`):
- `event: "sent"` → запись в `x_dm_dispatches` + событие лида `x_dm_sent` (учёт дневных лимитов `<= 15/акк`, `<= 50/день` и `RP100`).
- `event: "replied"` → запись `replied` + автоматический **`global_stop_all_channels_for_lead`** (`TG + WA + X`).
- `event: "session_expired"` / `"challenge_blocked"` → фиксация ошибки и изоляция аккаунта до ручного перелогина через `noVNC`.
