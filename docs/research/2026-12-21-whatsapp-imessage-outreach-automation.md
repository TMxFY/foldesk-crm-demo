# Плейбук автоматизации WhatsApp, iMessage, Cold Call и Social DM (без банов, 2026)

> **Короткий вывод (2 предложения):** Для WhatsApp поднимаем бесплатный **`WAHA` (`GOWS`, >= `v2026.6.1`)** в Docker на Contabo VPS с **физическими UK `giffgaff`/EU SIM** и **1 мобильным/ISP-прокси на аккаунт** (никогда не брать VPS-IP, виртуальные номера, aged-аккаунты и индийские `+91` SIM). Для US iMessage все managed-API (`Sendblue`, `Linq`, `LoopMessage`) в 2025–2026 жёстко режут холодный B2B по ToS и стоят `$105–$260+/линия/мес`, поэтому самый надёжный и дешёвый путь — **свой Mac + `BlueBubbles` (`Private API`, без AppleScript) или `imsg` CLI + 2–3 US eSIM `Tello` (`$5–$10/мес` за линию)** в связке с **Quo / CloudTalk** для звонков и 1-click очередью для IG/X DM; весь DIY-стек на **1,000 касаний/мес** укладывается в **`~$75–$165/мес`**.

- **Источник ресёрча:** 3 трека веб-исследования + живой скан `treg` по **12 запросам Reddit (`275+` тредов + 13 полных веток комментариев)** и **12 запросам X (`134` поста)**; суммарный расход `treg`: **`$0.0274`** (баланс `treg` после ресёрча: `~$18.47`).
- **Операционная модель:** под существующую инфраструктуру `crmtg` (`169.58.145.85`, `/opt/crmtg`, `127.0.0.1:18084`), Android-смартфоны / `Cudy WR3000P` и Mac.

---

## 1. WhatsApp: что использовать, где брать аккаунты и как не улететь в бан

### 1.1 Сравнение движков и API

| Решение | Модель | Цена (2026) | Плюсы | Минусы / риск бана |
|---|---|---|---|---|
| **`WAHA` (`devlikeapro/waha`, движок `GOWS`)** ✅ **Выбор №1** | Self-hosted Docker REST + Swagger + Dashboard | **`$0` OSS** (с `v2026.6.1` Plus слили в Core) | Go WebSocket (`whatsmeow` под капотом), минимум RAM, `check-exists`, реальный QR (`/screenshot`), webhooks, per-session прокси | Неофициальный протокол → выживание зависит от SIM, IP и прогрева |
| **`whatsmeow` / `neonize`** | Go-библиотека / Python-обёртка | `$0` OSS | Минимальные накладные расходы | Всё писать руками (рестарты, очереди, QR UI, прокси) |
| **`Evolution API v2`** | Docker (Node/Baileys + PG + Redis) | `$0` OSS | Готовый UI, n8n/Chatwoot | Зависит от Baileys v7 RC (ломаются handshake/stanza, ждёшь патчи) |
| **`Unipile`** | Облачный мульти-канал (WA + LI + IG + Email) | **`€49 (~$55)/мес`** до 10 акков (далее `€5`/акк за весь флот) | Не нужен Docker/VPS для сессий | Тот же риск бана WA; переплата при росте; чужая точка отказа |
| **`Whapi.cloud`** | Hosted WA API | **`$29–$35/мес` за 1 номер** | Простой онбординг | Дорого на 5–10 номерах; всё равно банит за холодный спам |
| **`TimelinesAI`** | Shared Inbox + CRM | `$35–$49/юзер/мес` | Удобный UI менеджерам | Рекламирует виртуальные номера по `$2/мес` (**убивает аккаунт баном!**) |
| **`Periskope`** | Multi-number + группы | `$15–$35/юзер/мес` + `$25–$35`/доп. номер | Топ для групп | Дорого для холодного флота |
| **Meta Cloud API (Official)** | Официальный HTTP API | По доставленному сообщению (Marketing самый дорогой, 1,000 service/мес бесплатно) | Ноль банов за неоф. клиент | **НЕ подходит для холодного B2B:** обязателен opt-in, премодерация шаблонов, мгновенная заморозка Quality Rating (`Green→Red`) |

> **Почему `WAHA GOWS` в Docker, а не `neonize` внутри Python-процесса `crmtg`:**
> В локальном репо `app/whatsapp_gateway.py` уже удалён (коммит `3154037`), остался только стаб `_inspect_whatsmeow_db()` в `app/accounts.py:50` и `neonize>=0.10.0` в `requirements.txt`. Вынос `WAHA (GOWS)` в отдельный локальный Docker-контейнер на `127.0.0.1:3000` изолирует падения Go-сокетов от FastAPI, даёт готовый `/swagger`, персистентный volume `.sessions` (именно потеря volume — главная причина отвалов по отзывам `r/n8n`) и отдельный прокси на каждую сессию.

### 1.2 Где покупать WhatsApp-аккаунты / SIM (и что НЕ покупать НИКОГДА)

| Источник номера | Вердикт | Правила жизни / цена |
|---|---|---|
| **Физическая SIM / eSIM UK `giffgaff` PAYG** ✅ | **Рекомендуем** | Заказывается/активируется легко; правило **186 дней** — раз в 3–5 мес отправить 1 платное SMS/звонок (входящие SMS и Wi-Fi НЕ продлевают жизнь!). Баланс не сгорает. |
| **Физическая SIM / eSIM EU (`Vodafone`, `Lycamobile` UK/EU)** ✅ | **Рекомендуем** | Требуется платное действие раз в 90–270 дней (проверить тариф страны). |
| **Связка Dual-SIM: домашняя MNO SIM + `Airalo`** ✅ | **Для поездок** | `Airalo` — data-only (нет SMS). Держишь MNO SIM включённой (Data Roaming **OFF**, ловит входящие OTP) + `Airalo` для трафика. **Никогда не переустанавливай WA за границей, пока не проверил приём SMS.** |
| **Виртуальные / VoIP номера (`Google Voice`, `TextNow`, SMS-активаторы)** ❌ | **БАН** | Подтверждено `r/whatsapp`: WhatsApp **официально внёс запрет виртуальных номеров в ToS** — мгновенный бан или уже отравленный номер от прошлого владельца. |
| **Покупка «aged WhatsApp accounts» с рук** ❌ | **СКАМ / БАН** | Старый владелец сохраняет вектор восстановления / linked sessions; при переезде на другой IP/устройство/страну всё равно прилетает takeover-бан; высокий риск инфостилеров. |
| **Индийские `+91` SIM (АЛЕРМ декабря 2026!)** ❌ | **БАН / ВЫЛЕТ** | По данным `r/india` и `r/whatsapp` (декабрь 2026), правительство Индии вводит обязательный **SIM-binding с 1 января 2027**: без физической SIM в телефоне WA отключается, а **WhatsApp Web вылетает каждые 6 часов**. |

### 1.3 Прокси и IP-изоляция (главная причина банов на VPS)
- **Datacenter IP (`Contabo`, AWS, OVH, DigitalOcean)** → **максимальный риск бана**. Никогда не выпускай WAHA-сессию напрямую с IP `169.58.145.85`.
- **Static Residential ISP proxy** → средний риск, строго **1 аккаунт = 1 выделенный IP** (без ротации, иначе геопрыжки выглядят как взлом).
- **4G / 5G Mobile proxy (страна прокси = страна SIM)** → **минимальный риск (индустриальный стандарт)**: операторский CGNAT прячет тебя среди тысяч реальных людей.
- **Твой бесплатный DIY-резерв:** существующие Android-смартфоны с физическими SIM + `Cudy WR3000P` / WireGuard или раздача мобильного интернета (заменяет платный прокси для первых 2–3 линий).

### 1.4 Анти-бан протокол и прогрев WhatsApp (Дни 1–14)

| Дни | Новых холодных чатов / день | Обязательные действия |
|---|---|---|
| **Дни 1–2** | **0** | Регистрация на реальном Android, фото, имя, bio/About, пассивная отлёжка. |
| **Дни 3–5** | **0 (День 3) → 5–10 (Дни 4–7)** | Живая переписка со своими контактами/другими SIM. Соотношение **3 входящих : 1 исходящее**. |
| **Дни 4–7** | **5–10** | Только уникальный текст, **0 ссылок / 0 картинок / 0 PDF / 0 `bit.ly`**. |
| **Дни 8–10** | **15–20** | Рост только если есть ответы и нет жалоб. |
| **Дни 11–14+** | **25–30** | Рабочий потолок на 1 прогретую SIM (30 SIM-дней → `500–750` чатов/мес с 1 номера, безопасно **250–350** с 1 номера или `2–3` номера на 600–900 чатов). |

**Жёсткие триггеры авто-паузы (вшить в `crmtg`):**
- **Агрессивный `check-exists` (`IsOnWhatsApp`) банит номер быстрее рассылки!** → вызывать **ровно 1 раз на лид** и навсегда кэшировать в БД `crmtg`.
- **Typing & Jitter:** эмуляция `typing...` на **3–7 секунд**, рандомная пауза **от 30 сек до нескольких минут** между сообщениями (никаких ровных 60с!).
- **Окно отправки:** **09:00–18:00** по локальному времени получателя (жёсткий стоп 22:00–07:00).
- **Reply ratio:** цель **>30%**; если упал **<10% → автоматическая пауза кампании**.
- **Block / Report rate:** держать **<1–2%** (на новом номере достаточно 2–3 жалоб в первый день).
- **Правило ссылок:** **0 ссылок в Step 1** (и первые 7–14 дней жизни номера); домен/демо отправлять **только после ответа** лида.
- **Уникальность текста:** на `r/n8n` подтверждают — имя, бренд, Organic Gap в каждом сообщении (ни одного одинакового шаблона подряд).

---

## 2. iMessage (`+1` US): честный разбор API vs свой Mac

### 2.1 Managed iMessage API (почему они НЕ подходят для холодного старта)

| Провайдер | Цена / линия / мес | Холодный B2B по ToS | Что реально нашли на Reddit / X / в доках (2025–2026) |
|---|---|---|---|
| **Sendblue** | **`$100/мес`** (inbound-first) · Outbound **custom (`$1,000+/мес` по отзывам `r/gohighlevel`)** | **Запрещён** на тарифе `$100` | Выпустили `@sendblue/cli`, **НО сооснователь Никита покинул Sendblue** (`@nikita_builds`); на `r/WholesaleRealestate` смешанные/негативные отзывы (*"didn't notice a difference"*, *"rubbish"*). |
| **Linq** (ex-Linq Blue) | **`$260/мес`** (`$199/мес` в старой ветке) | **Отговоривают / запрещён в AUP** | Подняли **`$27M`**, интегрировались в Vercel Connect, ушли в AI-агентов/энтерпрайз. В `r/gohighlevel` жалобы на медленный саппорт/API и разоблачение астротурфинга OP. |
| **LoopMessage** | **`~$105–$130/мес`** (`$59.99` база + `$15` номер + `$15` fallback + `$30` `Init`) + **`$45–$60` сетап** | Требует opt-in | Старт прогрева с **2 новых диалогов/день** — чтобы делать 20/день, часто нужны 2 линии (`$210–$240/мес`). |
| **Photon (`@PhotonHQ`)** | Free (inbound, 25 юз.) · Pro `$25` · **Business `$250/линия/мес`** | Позиционируется под outbound | Без своего Mac; заявлено **до ~50 новых контактов/день на выделенной линии** (`Hermes Agent` интегрировал Photon вместо BlueBubbles). Самый понятный *managed*-вариант, но `$250/мес` за линию. |
| **Blooio** | Shared `$39` · Inbound `$98` · **Commercial Dedicated `$289/мес`** (`$195` от 6+ линий) | Заточен под Apple Messages for Business | Дорого для теста 1-го канала. |

### 2.2 DIY-архитектура: свой Mac + `BlueBubbles` (`Private API`) / `imsg` CLI + US eSIM **`Tello`** ✅ **Выбор №1**

**Почему это бьёт все SaaS для теста и малого/среднего объёма:**
- **Цена:** **`$0` SaaS** + **`$5–$10/мес` за 1 реальный US-номер `Tello` eSIM** (Wi-Fi Calling работает из любой точки мира, активация по QR за 5 минут; `Mint Mobile` — альтернатива `$15/мес`, но оплата от 3 мес). *VoIP (`Google Voice`) не активирует iMessage или сразу банится.*
- **Ноль чужих AUP/ToS-блокировок** со стороны SaaS-посредника и полный контроль лимитов/прогрева прямо из `crmtg`.
- **Критичный технический нюанс для macOS Sequoia / Tahoe (2025–2026):**
  - Старый **AppleScript (`tell application "Messages"`) сломан** на Sequoia/Tahoe (ошибки `-1700` type-matching и блокировки).
  - **Рабочее решение:**
    1. **Вариант A — `BlueBubbles Server` с `method=private-api`** (нужен выделенный Mac / Mac mini или отдельный пользователь macOS; **требуется выключить SIP** `csrutil disable` в Recovery Mode, чтобы инжектился Helper Bundle в `Messages.app` — *не делать на основном рабочем Маке с секретами!*, лучше б/у Mac mini M1/M2). Выдаёт REST API + webhooks + typing indicators + reactions + reliable send.
    2. **Вариант B — CLI `imsg` (как в OpenClaw)** — JSON-RPC поверх `chat.db` + `Messages.app`, нужны только `Full Disk Access` и `Automation` permissions в macOS System Settings.
- **Анти-бан правила Apple iMessage (по `r/applehelp` + практикам):**
  - **Главная угроза — кнопка `"Report Junk"`:** по отзывам `r/applehelp`, если Apple пометил номер как iMessage-спам, **поддержка почти никогда не снимает бан** → проще и быстрее сменить `Tello` eSIM (`$5–$10`), поэтому **держать 2–3 линии параллельно** (не складывать всё в 1 номер).
  - **Прогрев Apple ID:** 10–14 дней (сначала переписка между своими устройствами/друзьями → `2–5/день` → `10–15/день` → безопасный рабочий потолок **`15–20 новых/день/линия`**).
  - **0 ссылок и 0 вложений в Step 1**, уникальный текст с именем и Organic Gap, отправка **только в рабочие часы США (9–17 по TZ штата)**.
  - **Реалистичная конверсия (`r/WholesaleRealestate`):** на части аудитории iPhone даёт синий пузырь и высокий отклик (плюс *invisible ink* хайп из X `@bigmonte` — не использовать массово, лучше чистый короткий хук), но реальная магия — **комбо «холодный звонок → мгновенный iMessage при неответе»**.
  - **Почему не обычный SMS:** массовый US A2P 10DLC требует регистрации бренда/кампании (TCR), явного opt-in и режется операторами.

---

## 3. US Cold Calling (`400–600 звонков/мес`) + IG / X DM (`300/мес`)

### 3.1 US Cold Calling стек (с webhook → авто-iMessage при неответе)

| Сервис | Цена / сит (год / мес) | Мин. ситов и скрытые платежи | Local Presence | STIR/SHAKEN + CNAM | Webhooks / API |
|---|---|---|---|---|---|
| **Quo (ex-OpenPhone)** ✅ | Starter `$15 / $19` · Business **`$23 / $33`** | **1 сит**; доп. номер `$5/мес`; TCR `~$19.50` разово + `$1.50–$3/мес` | Вручную (`$5`/номер) | Поддерживается через операторов | **Да** (POST webhooks: missed/completed, recording, AI summary) |
| **CloudTalk Essential** ✅ | **`$29 / $39`** | **1 сит**; **`+11%` US fee** (`~$32–$43/мес` итог) | Вручную (`~$6`/номер) | **STIR/SHAKEN + CNAM бесплатно** + spam analytics | **Да** (только на Essential+, НЕ на Starter!) |
| **Close Essentials** | `$35 / $49` | **1 сит**; `~$0.02/мин` + `$1`/номер (оценка `~$15–$25/мес`) | **Нативно + липкий номер под лида** | Через Twilio (ручная рег. EIN) | Да (Open API + webhooks) |
| **Aircall** | `$30 / $40` | **Мин. 3 сита (`$90–$120/мес` пол)** | Ручной / Pro | Да + платный Branded Caller ID | Да |
| **Kixie** | Quote-only (`~$95–$185+/мес`) | + доплата за `ConnectionBoost` | Лучший (`ConnectionBoost` + Hiya/First Orion) | Да | Да |

**Рекомендация:** **Quo Business (`$23–$33/мес`)** или **CloudTalk Essential (`~$32–$43/мес` с готовым STIR/SHAKEN + CNAM)**.

### 3.2 Instagram DM и X (Twitter) DM (`~300/мес` = `~15/день`)
- **Drippi ЗАКРЫТ** (не тратить время).
- **ManyChat (`$15–$25/мес`)** и **Hypefury (`$19–$49/мес`)** — **ТОЛЬКО inbound / opt-in** (ответ на коммент `"INFO"`), для холодных списков непригодны.
- **HeyReach** — нативный под LinkedIn, **не** под IG cold DM.
- **Серый софт (`ColdDMs`, `DMpro`-класс):** **`$118–$347/мес`** суммарно, нарушает ToS Meta/X, высокий риск `Action Block` (24–72ч) / shadowban (7–14д) / пермабана.
- **Умный выбор на 15 DM/день:** **полу-авто очередь в 1 клик из `crmtg` (`$0` SaaS, 15–30 мин/день для VA/сеттера)**. На человеческом темпе (20–40 IG/день, 30–50 X/день) риск бана минимальный. *(Справочно из репо `Skill Foundry`: `3.3%` reply rate на `1M+` X DM — окружение к телефону, а не главный канал.)*

---

## 4. Итоговый бюджет на 1,000 проверенных касаний/мес

| Блок (1,000 касаний/мес) | Lean DIY (рекомендуем) | Managed API (минимум возни) |
|---|---|---|
| **~400 US: Cold Call** | Quo / CloudTalk: **`$19–$43/мес`** | Close Essentials + usage: **`$50–$74/мес`** |
| **~400 US: iMessage** | **2–3× Tello eSIM (`$15–$30/мес`) + б/у Mac mini / BlueBubbles (`$0` SaaS)** | LoopMessage (`$105–$240/мес`) или Photon (`$250/мес`) |
| **~300 UK/EU: WA + TG** | **`WAHA GOWS` (`$0`)** + 2–3× UK `giffgaff` SIM (`~$0–$10/мес` с keep-alive) + 2–3× mobile/ISP прокси (`~$40–$90/мес`) + TG Premium (`~$8–$15/мес`) | `Unipile` (`$55/мес` до 10 акков) + SIM + прокси |
| **~300 IG / X DM** | **1-click VA очередь (`$0` SaaS)** (+ время VA) | ManyChat + Hypefury opt-in (`$34–$74/мес`) |
| **ИТОГО SaaS + связь / мес** | **`~$82–$188/мес`** *(+ разово Mac mini если нет свободного, и SIM ~$10–$20)* | **`~$244–$443+/мес`** *(+ выше ToS-ограничения на холод)* |

---

## 5. План «Что поднять завтра» (пошаговая архитектура с `crmtg`)

### Шаг 1 — Завтра (2 часа): WhatsApp-рельса (`WAHA GOWS`) на VPS Contabo
1. Купить **2–3 физические UK `giffgaff` SIM** (активировать в существующих Android-телефонах; **не** `+91`, **не** SMS-активаторы) + **2–3 выделенных UK 4G/5G или static ISP прокси** (или временно раздачу через телефон/WireGuard).
2. Поднять `WAHA GOWS` на Contabo **`169.58.145.85`**, привязав **строго к `127.0.0.1:3000`** (никакого публичного порта!):
   ```yaml
   services:
     waha:
       image: devlikeapro/waha:latest   # обязательно >= 2026.6.1 (OSS с GOWS)
       container_name: waha
       ports:
         - "127.0.0.1:3000:3000"
       environment:
         - WHATSAPP_DEFAULT_ENGINE=GOWS
         - WHATSAPP_RESTART_ALL_SESSIONS=True
       volumes:
         - ./waha_sessions:/app/.sessions
       restart: unless-stopped
   ```
   *(Перед стартом сверить в `/swagger` точные имена env для API-ключа, webhook URL и proxy на сессию.)*
3. Вернуть лёгкий `app/whatsapp_gateway.py` (HTTP-адаптер на `httpx` → `127.0.0.1:3000`):
   - `POST /api/sessions` + `GET /api/sessions/{session}/screenshot` (настоящий QR в админке `crmtg`, без фейков — `AGENTS.md` Rule 6).
   - `GET /api/contacts/check-exists` — **1 раз на номер + вечный кэш в `crmtg` DB** (сразу прогнать наши 8 UK/EU/CIS-номеров из `dual_track_canary`!).
   - `POST /api/sendText` с очередью: 15–25/день (после 14д прогрева), 9–18 local time, `typing...` 3–7с, jitter 30–240с, **0 ссылок в Step 1**, **circuit breaker `<10%` reply ratio**.
   - Webhook `POST http://host.docker.internal:18084/api/webhooks/waha` (с секретным заголовком) → единый инбокс ответов рядом с Telegram.
4. Запустить **прогрев Дни 1–14** на 2–3 UK SIM (первые 3 дня — 0 холодных, 3:1 входящие/исходящие).

### Шаг 2 — Завтра (1–2 часа): US iMessage + Call рельса
1. Зарегистрировать **2 US eSIM `Tello`** (`$5–$10/мес` каждая, Wi-Fi Calling) → привязать к отдельным Apple ID на **выделенном Mac / Mac mini** (не на основном рабочем Маке с секретами!).
2. Поднять `BlueBubbles Server` (`csrutil disable`, **`method=private-api`**, не AppleScript!) → REST-адаптер в `crmtg` с лимитом `2–5/день` первую неделю → `15–20/день/линия`, **0 ссылок в Step 1**, пауза при спам-флаге.
3. Подключить **Quo Business (`$23–$33/мес`)** или **CloudTalk Essential (`~$32–$43/мес`)** → webhook `call.missed` / `voicemail` бьёт в `crmtg` → через 60–180 сек автоматически ставит короткий iMessage-фоллоуап (без ссылок!).

### Шаг 3 — Сразу завтра (30 мин): Очередь первых 20 живых лидов из уже собранных баз
1. Не тратя `$` на новый сбор, загрузить наши **6 TrestleIQ Grade A/B `+1` номеров**, **8 UK/EU/CIS мобильных** (после живого `WAHA check-exists`) и **живой TG `@jsavinson` (`offline_0d`) / `@sb489` / `@aumehta` / `Nadav Mills` (`offline_2d`)** в `crmtg` как ручную/полу-авто очередь `current_step == 0` (**Step 1 строго до follow-up**, `SoftUGC` бренд, 0 `CreatorOS`).

---

## Неразрешённые развилки и риски (честно до запуска)
1. **Точные env/payload `WAHA >= 2026.6.1`:** `WHATSAPP_HOOK_*`, proxy-поля и endpoint `startTyping` сверить в живом `/swagger` контейнера при первом запуске.
2. **Наличие свободного Mac:** если свободного Mac/Mac mini нет, альтернатива без железа — **Photon Business (`$250/линия/мес`)** или ручная отправка с физического iPhone + `Tello` eSIM (на 20 US лидах/день занимает 10–15 мин!).
3. **Запас по прокси-бюджету:** коммерческие 4G/5G прокси стоят по-разному по странам (ориентир `$20–$40/порт/мес` — проверить у выбранного поставщика до покупки).
4. **Правовой комплаенс:** холодные US звонки/SMS/iMessage регулируются TCPA/DNC; автоматизированные холодные DM в IG/X/WA нарушают ToS платформ — работаем малыми персонализированными объёмами.

---

## Источники (первичные доки + живые треды `treg`)
- **WAHA (`v2026.6.1` OSS/GOWS merge & `check-exists`):** [github.com/devlikeapro/waha](https://github.com/devlikeapro/waha), [devlike.pro](https://devlike.pro), [r/n8n: Switching from Waha to Evolution API](https://www.reddit.com/r/n8n/comments/1svwsio/switching_from_waha_to_evolution_api_for_n8n/), [r/n8n: How risky is Evolution API](https://www.reddit.com/r/n8n/comments/1wn84e2/how_risky_is_evolution_api_for_my_usecase/)
- **WhatsApp SIM-binding & виртуальные номера:** [r/india: SIM binding starts Jan 1](https://www.reddit.com/r/india/comments/1ycj116/sim_binding_starts_january_1_what_whatsapp_users/), [r/whatsapp: SIM binding](https://www.reddit.com/r/whatsapp/comments/1yoho9c/whatsapp_has_finally_surrendered_to_indias/), [r/whatsapp: virtual numbers](https://www.reddit.com/r/whatsapp/comments/1gw44bc/which_virtual_number_service_can_i_use_to_pass/), [giffgaff 186-day rule](https://www.giffgaff.com)
- **iMessage API vs DIY:** [r/gohighlevel: Linq Blue vs SendBlue](https://www.reddit.com/r/gohighlevel/comments/1lxaryp/anyone_compared_linq_blue_vs_sendblue_for/), [r/WholesaleRealestate: SendBlue](https://www.reddit.com/r/WholesaleRealestate/comments/1urcsaj/sendblue_anybody_use_it/), [r/applehelp: iMessage spam lockout](https://www.reddit.com/r/applehelp/comments/1m89vrn/my_phone_number_was_wrongly_flagged_as_imessage/), [X @nikita_builds (Sendblue)](https://x.com/i/web/status/2092257609063547378), [X @elliott__potter (Linq $27M)](https://x.com/i/web/status/2036179677014900796), [X @iamlukethedev (Photon vs BlueBubbles)](https://x.com/i/web/status/2068059502180479268), `bluebubbles.app`, `photon.codes`, `tello.com`, `loopmessage.com`, `linqapp.com`, `sendblue.com`
- **Cold Calling & IG/X DM:** `quo.com`, `cloudtalk.io`, `close.com`, `aircall.io`, `kixie.com`, `colddms.com`, `dmpro.ai`, `manychat.com`, `hypefury.com`
- **Внутренние доки репо:** `docs/research/2026-12-11-b2b-cold-outreach-top-operators-softugc.md`, `docs/VERIFICATION_PLAYBOOKS.md`, `app/accounts.py:50`
- **Сырой дайджест `treg` (X + Reddit):** [treg_x_reddit_digest.md](file:///Users/timofei/.gemini/antigravity/brain/123912c0-d804-4191-8742-ead2d00cfe9b/scratch/treg_x_reddit_digest.md)
