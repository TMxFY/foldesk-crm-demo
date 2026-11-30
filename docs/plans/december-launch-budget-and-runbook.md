# Декабрьский запуск `crmtg` (Wave C): Смета «Старт-тест» и Day 1 Runbook

> **Зафиксированная конфигурация (`A1–A4` + Maritime `x-sidecar`, `2026-11-30`):**
> **3 активных мессенджера** — **Telegram** (`10` Premium, без `+7` в EN/GCC), **WhatsApp non-US** (`2` SIM, жёсткий блок `+1` США), **X Blue DM через Maritime `x-sidecar`** (`3` aged-аккаунта, headed `Xvfb` + `noVNC`). **Cold Email (`Warmbly`) выключен до февраля (`$0`).**

---

## 1. Детализированная смета — Старт-тест (Декабрь, без Cold Email)

### 1.1 Разовые затраты на старте (закупка аккаунтов и SIM)

| Статья | Объём и требования | Бюджет |
|---|---|---:|
| **Telegram-аккаунты (новые)** | **8 акков**: `4` US/UK + `4` EU/TR, отлёга `3–6+` мес, строго **не-VoIP** *(плюс действующий `+90` TR и бесплатный `+995` GE партнёра = итого 10 акков)* | **`$65–120`** |
| **WhatsApp non-US SIM/eSIM** | **2 SIM/eSIM** (UK / EU / TR / UAE; холодный WA на `+1` США заблокирован) | **`$30–50`** |
| **X (Twitter) aged-аккаунты** | **3 акка** (`2018–2022`, с родным email + 2FA) под Maritime `x-sidecar` | **`$15–30`** |
| **ИТОГО РАЗОВО** | — | **`~$110–200`** |

### 1.2 Ежемесячные затраты (декабрь и далее до включения почты)

| Статья | Объём / тариф | Бюджет/мес | Примечание |
|---|---|---:|---|
| **TG Premium** | `10` аккаунтов (`~$4/акк/мес` через Fragment/крипту) | **`$40`** | Нужен для `premium_only` получателей без трат Stars |
| **X Blue / Verified** | `3` аккаунта (`3 × $8/мес`) | **`$24`** | Пробой DM-фильтра + pre-warm лайк + `@Dre_Ghost_` |
| **WhatsApp non-US SIM** | Поддержание `2` линий (`2 × $5/мес`) | **`$10`** | Физические/eSIM номера без VoIP |
| **`treg` (pay-per-call)** | Apollo ICP + обогащение, кап **`$5–10/день`** | **`$150–250`** | `TREG_TOKEN` уже активен на `softugc-v2` |
| **`Groq Whisper` STT** | `whisper-large-v3-turbo` (`~$0.04/ч`) | **`$2–5`** | Авто-расшифровка голосовых и видео-кружков в Inbox v2 |
| **`NodeMaven` 1:1 прокси** | Sticky резидентные прокси на TG/WA/X | **`$0–20`** | `NODEMAVEN_API_KEY` уже оплачен; доплата только при росте трафика |
| **VPS `softugc-v2`, Maritime VM, `crmtg`, LLM, R2, `WAHA Core`, `x-sidecar`** | Self-hosted / уже оплаченная инфра | **`$0`** | 0 новых подписок |
| **Cold Email (`Warmbly` + 20 ящиков/доменов)** | Выключен до февраля (`CRMTG_COLD_EMAIL_ENABLED=0`) | **`$0`** | Экономия `$300–400/мес` в декабре–январе |
| **SaaS-подписки и TG Paid Stars** | Store Leads / Smartlead / BuiltWith / Paid Stars | **`$0`** | 100% In-House + `$0` Stars policy |
| **ИТОГО В МЕСЯЦ** | — | **`~$225–355/мес`** | Сумма по строкам: `$226–349/мес` |

- **Итого 1-й месяц «под ключ» (разово + подписки/трафик):** **`~$335–555`**, со 2-го месяца — **`~$225–355/мес`**.
- **Ожидаемый рабочий объём:** `~200–250` целевых касаний/день (`10` TG × `15–20`/д + `2` WA × `6`/д + `3` X Blue × `10–15`/д) → ориентир **`18–25` квалифицированных созвонов/мес**.
- **Опция масштабирования с февраля:** включить `CRMTG_COLD_EMAIL_ENABLED=1` + поднять `deploy/warmbly/` (email-лиды уже копятся в `email_backlog` без потерь), при росте добавить ещё `5–6` TG Premium и `2` WA SIM.

---

## 2. Пошаговый Day 1 чек-лист выкатки (`softugc-v2` + Maritime VM + Canary=5)

> **Продакшн-хост `crm.softugc.com`:** `softugc-v2` (`5.183.35.229`, `/opt/crmtg`, `crmtg.service` на `127.0.0.1:18084`).
> **Священные правила:** только бренд **SoftUGC**, `Step 1` строго до follow-up, только свежие лиды (`current_step == 0`), только личка (`Private-DM-Only`), `$0` Telegram Paid Stars, `0` обходов CAPTCHA, `0` фейковых сессий (Gate H), строгий **Rule 5 Canary=5** до запуска автопилота.

### Шаг 1. Предполётная проверка и выкатка кода на `softugc-v2`

- [ ] **Прогнать полный гейт на PR #11:** `bash scripts/verify.sh` (Gates A–AB, `proactive_audit.py --self-test`, `pytest`, сборка `frontend`) → `exit 0`.
- [ ] **После прямого «выкатывай» от владельца — влить PR #11 в `main`:** workflow `.github/workflows/deploy-vps.yml` автоматически сделает горячий бэкап SQLite (`/opt/crmtg/backups/`), пересоберёт `frontend`, обновит `crmtg.service` / `crmtg-leadgen.{service,timer}`, прогонит `proactive_audit.py --heal` и проверит `GET /api/health?deep=1` на `127.0.0.1:18084` (при сбое сработает авто-откат).

### Шаг 2. Настройка окружения, таймеров и `WAHA Core` на `softugc-v2`

- [ ] **Проверить `/opt/crmtg/.env`** (права `600`, секреты только в `.env`):
  ```env
  # Cold Email выключен до февраля ($0) — deploy/warmbly/ НЕ запускаем
  CRMTG_COLD_EMAIL_ENABLED=0
  # Локальный headless Playwright для X DM выключен (CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT не задаём)

  # Новые ключи Wave C (TREG_TOKEN, NODEMAVEN_API_KEY, LLM, R2, MCP_API_KEY уже стоят)
  GROQ_API_KEY=<ключ-groq-для-whisper-stt>
  CALCOM_WEBHOOK_SECRET=<секрет-calcom-для-rp100>
  WAHA_API_KEY=<секрет-для-локального-waha>
  # Опционально: ROOTDATA_API_KEY=<бесплатный-ключ-1000-calls/мес>
  ```
- [ ] **Установить и активировать отдельный таймер `follower_graph`** (изолирован от 3ч цикла лидгена):
  ```bash
  install -m 0644 /opt/crmtg/deploy/systemd/crmtg-follower-graph.service /etc/systemd/system/
  install -m 0644 /opt/crmtg/deploy/systemd/crmtg-follower-graph.timer /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now crmtg-follower-graph.timer
  systemctl list-timers 'crmtg-*'
  ```
- [ ] **Поднять self-hosted `WAHA Core` (`$0` Docker, строго `127.0.0.1:3088`):**
  ```bash
  cd /opt/crmtg/deploy/waha
  WAHA_API_KEY="$(grep -E '^WAHA_API_KEY=' /opt/crmtg/.env | cut -d= -f2-)" docker compose up -d
  curl -fsS http://127.0.0.1:3088/ping
  ```
- [ ] **Выставить стартовый дневной кап `treg`:** в настройках лидгена CRM задать `daily_budget_cap_usd = 8.0` (или `10.0` в рамках Старт-теста `$5–10/день`).
- [ ] **Проверить Deep Health и аудит БД:**
  ```bash
  /opt/crmtg/.venv/bin/python /opt/crmtg/scripts/proactive_audit.py --db /opt/crmtg/data/crm.db
  curl -fsS -H "Authorization: Bearer $MCP_API_KEY" 'http://127.0.0.1:18084/api/health?deep=1'
  ```
  Убедиться, что `db_ok=true`, `reply_alert_guard_ok=true`, `icp_hygiene_ok=true`, `leadgen_ready=true`, `tg_lease_ready=true`.

### Шаг 3. Развёртывание Maritime `x-sidecar` (Maritime VM) и связка с `softugc-v2`

Подробные команды и JSON-схемы — в `deploy/x-sidecar/README.md`.

- [ ] **На Maritime VM:** сгенерировать `X_SIDECAR_TOKEN` и `X_NOVNC_PASSWORD`, указать `CRMTG_REPORT_URL=https://crm.softugc.com/api/x-dm/report` и поднять контейнер:
  ```bash
  cd /opt/crmtg/deploy/x-sidecar
  docker compose --env-file .env up -d --build
  curl -fsS http://127.0.0.1:8821/healthz
  ```
- [ ] **Через SSH-туннель `noVNC` (`ssh -N -L 6080:127.0.0.1:6080 -L 8821:127.0.0.1:8821 <maritime-host>`):** одноразово залогинить `x_blue_1`, `x_blue_2`, `x_blue_3` через `POST /v1/accounts/{id}/open-login` + `http://127.0.0.1:6080/vnc.html`, назначив **3 разных 1:1 sticky `NodeMaven` прокси**. Убедиться, что открыта `x.com/home`, затем закрыть туннель `noVNC`.
- [ ] **Связать `softugc-v2 → Maritime:8821`** через приватную сеть (WireGuard/Tailscale) или постоянный SSH-туннель (`127.0.0.1:8821`), добавить `X_SIDECAR_URL` и `X_SIDECAR_TOKEN` в `/opt/crmtg/.env` и выполнить `systemctl restart crmtg.service`.
- [ ] **Проверить round-trip:** `GET /health` на `X_SIDECAR_URL` (`200 OK`), `GET /api/x-dm/queue` на `crmtg`, тестовый вызов `POST /v1/dm/poll-replies` (`200 OK`).

### Шаг 4. Онбординг пула аккаунтов (3 канала)

- [ ] **Telegram (`10` Premium):** подключить `+90` (`TR`), бесплатный `+995` (`GE`) и `8` закупленных не-VoIP (`4` US/UK + `4` EU/TR) с 1:1 sticky `NodeMaven` прокси. В UI `Outreach → Account-Pool Health Matrix` убедиться, что `GE`/`TR`/`EU`/`US` отображаются как разрешённые non-CIS, а `+7` помечены как `CIS` (исключены из `Whales EN`/`GCC`). Для свежих аккаунтов включить 14-дневный A2A Warmup Pool; `ImportContactsRequest` на боевых аккаунтах заблокирован.
- [ ] **WhatsApp (`2` non-US SIM):** авторизовать 2 прогретые non-US SIM в `whatsapp_gateway` с 1:1 прокси; проверить активную защиту (`+1` US заблокирован, лимит `<= 6` холодных/SIM/день, пауза `>= 480s`, Reply-to-Send breaker `<35%`, мгновенный cooldown на `Error 463`).
- [ ] **X Blue (`3` акка):** проверить в `GET /health` сайдкара статус `authenticated` для `x_blue_1..3` и дневные капы `<= 15` DM/акк/день, `<= 50` DM/день.

### Шаг 5. Обязательный Rule 5 Canary=5 Preview Gate (до старта автопилота!)

Запрещено переводить новые кампании из `draft` в `running` без прохождения всех 4 пунктов ниже:

- [ ] **1. Telegram Preview (5 реальных свежих лидов, `current_step == 0`):**
  Запустить `preview_outreach_batch` по целевой кампании (`Whales EN` / `GCC`) и проверить глазами все 5 карточек:
  - Строго бренд **SoftUGC** (0 устаревших названий);
  - Первым идёт строго **Step 1** (0 follow-up до Step 1);
  - Только verified личные `@username` (`0` каналов/групп/ботов) и **`$0` Paid Stars** (все `paid_stars` лиды ушли в рероут `WA / X DM`, 0 вызовов Warmbly);
  - Stratified A/B `50/50` (`Variant A` vs `Variant B @Dre_Ghost_`, `0` needy-фраз);
  - Назначены только `GE/TR/EU/US` аккаунты (`0` `+7` SIM).
- [ ] **2. X DM Preview (5 кандидатов, `dry_run=true`):**
  Вызвать `POST /api/x-dm/preview` (`{"limit": 5}`) и проверить валидность `@handle`, текст `@Dre_Ghost_` Ego Break, уникальность 1:1 прокси и отсутствие остановленных/DNC лидов.
- [ ] **3. WhatsApp Preview (5 non-US номеров):**
  Проверить `dry-run` на 5 номерах с `WAHA check-exists=true`, убедиться в отсутствии `+1` (US) номеров.
- [ ] **4. Canary=1 → Живой автопилот:**
  После явного «ок, запускай» от владельца отправить по `1` контрольному сообщению на канал → проверить доставку, `Global Reply-Stop` при ответе, AI Intent Triage + Groq Whisper расшифровку и 5/15-мин SLA пуш в `Inbox v2` → перевести кампании в `running`.

---

## 3. Быстрый справочник реакций на сбои

| Симптом | Автоматическая реакция системы | Действие оператора |
|---|---|---|
| `HTTP 409 session_expired` / `challenge_blocked` (X) | `crmtg` ставит на паузу только проблемный X-аккаунт (`skipped_session_expired`), остальные 2 продолжают работу; `0` попыток обхода капч | Открыть SSH-туннель `noVNC` (`127.0.0.1:6080`) и пройти вход/проверку вручную |
| Получатель требует `TG Paid Stars` | `$0` трат; автоматический рероут в `whatsapp_non_us` → `x_dm_sidecar` → `messenger_bridge_enrichment` + `email_backlog` | Никаких действий не требуется |
| `Unread-drop > 50%` на TG-аккаунте (`>= 15` отправок) | Авто-`cooldown` на `72ч` + атомарный failover `pending` лидов на живые аккаунты пула | Проверить аккаунт в `@SpamBot`, дать отдохнуть |
| `WhatsApp Error 463` или Reply-to-Send `< 35%` | Мгновенный стоп SIM без ретрая (`cooldown` 72ч) | Снизить темп, проверить текст Step 1 и прогрев SIM |
| Лид ответил в любом из 3 каналов | Автоматический **`Global Reply-Stop`** (`TG + WA + X`) + AI Intent Triage + 5/15-мин SLA пуш сеттеру | Подхватить диалог в `Inbox v2` через AI Reply Co-Pilot (`[✨ Draft]`, отправляет человек) |
