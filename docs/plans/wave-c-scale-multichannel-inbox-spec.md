# SPEC: Wave C — 100% In-House Масштабирование лидгена 5x–10x, Мультиканал и AI Master Inbox (`crmtg`)

Зафиксировано по итогам Deep HTML Grill (Раунд 1: `32/33`, Раунд 2: `6/6`, вердикт `READY_FOR_SPEC`), Deep Research и живого аудита продакшн-БД `softugc-v2` (`2026-11-30`).

---

## 1. Цель, бизнес-метрики и жёсткие принципы
- **Цель на 30 дней:** `20–30` квалифицированных созвонов/мес (`~$15k–$30k` новой выручки) и `15–30` живых позитивных ответов/день от китов в инбоксе.
- **Приоритетные вертикали (locked `q5`):**
  1. Consumer AI & Mobile Apps (подписки iOS/Android)
  2. D2C / E-com бренды (`$500k+/мес`, Shopify Plus, TikTok Shop)
  3. GCC / MENA бренды (AR + EN)
  4. Crypto / Web3 / TON / TMA проекты
  5. Prop Trading / Fintech / iGaming
- **Экономика и In-House принцип (locked `q3`, `q3a`, `r2_q2`, `r2_q3`):**
  - **`$0/мес` фиксированных SaaS-подписок** на лидген/обогащение/email-софт (отказ от Store Leads `$250`, BuiltWith `$495`, Foreplay `$149`, Prospeo `$49`, Smartlead `$94`).
  - Переменный кап в `budget_guard`: **`$25–$30/день`** (`treg` pay-per-call + Apify).
  - Стартовый бюджет на физическую инфру: **`$300–$600/мес`** (EU/TR/US SIM + 1:1 прокси + TG Premium + lookalike-домены/ящики для Cold Email).
- **Sacred Rules & Canary (`q21a`):**
  - Строго **SoftUGC** (0 `CreatorOS`), **Step 1 строго до любых follow-up**, **0 фейковых сессий/данных** (Gate H).
  - **Только личка (0 каналов/групп в таргете, locked `r2_q4`)** и **`$0` трат на Telegram Paid Stars**.
  - **Строгий Canary / Rule 5:** любая новая жила/кампания стартует в `draft` → превью 5 реальных лидов и текстов → явное подтверждение владельца → автопилот.
  - **НЕ трогаем процесс сеттера по кастомным демо-рилсам (`r2_q1`):** не навязываем полку чужих нишевых демо, не ломаем существующий флоу `сеттер → созвонщик → чат`.

---

## 2. Волна C1 (Старт немедленно — спасение TG, `$0`/treg жилы и AI Master Inbox P0)

### 2.1 Контур 1: Лечение потерь Telegram, пул аккаунтов и антибан (`tg-hygiene-failover`)
- **Hard Private-DM-Only Gate (`app/outreach.py`, `app/hygiene.py`, `leadgen/tg_web_client.py`):**
  - Жёсткий запрет ингеста и отправки на публичные каналы/группы/боты (устраняет `83` ошибки `You can't write in this chat`: `@fundingtraders`, `@PivexFundedOfficialCommunity` и др.) и на неверифицированные угаданные хендлы (устраняет фейки типа `@Nate_Herk` и 4 ошибки `No user has ...` в `C#22`).
- **Pre-Flight `users.getRequirementsToContact` без траты Stars (`app/telegram_gateway.py`, `app/outreach.py`):**
  - Перед отправкой батчем проверяем `free` | `premium_only` | `paid_stars`:
    - `premium_only` → маршрутизируем строго на TG Premium аккаунты пула;
    - `paid_stars` → **не платим Stars (`$0`)**, сразу переводим лида в альтернативный канал (`Warmbly Cold Email` / `WA` / `X DM`) с явной причиной `tg_paid_stars_rerouted`.
- **Ретрай таймаутов + Автофейловер пула + Уход с `+7` в EN (`app/outreach.py`, `app/accounts.py`):**
  - Ретрай до `3` попыток с exponential backoff на `Таймаут отправки в Telegram` (в `C#22` так потеряли 6 китов: `Tabby`, `Foodvisor`, `DeRUCCI`, `CatchBack Cards`).
  - **Account-Pool Health Matrix** (вкладка Рассылки/Статистика): per-account `read_rate 7d`, `positive_reply %`, `SpamBot/PeerFlood`, `SIM geo` + **атомарный автофейловер `pending` (`current_step = 0`)** с умершего/замороженного аккаунта на живые (устраняет `41` оборванную цепочку).
  - **Geo-Routing EN кампаний:** пометить `+7` SIM как `geo=CIS` (не назначать на `Whales EN` / `GCC`, где `+90` дал `22.7%` против `5.5%` у `+7`); подготовка пула к `15–20` EU/TR/US TG Premium аккаунтам.
  - **Запрет `ImportContactsRequest` на боевых outreach-аккаунтах** (заморозил `#35`) + жёсткий lease-lock против 2 IP (`#34`) + фикс голого `TelegramClient` в `app/main.py:1295`.
  - **14-дневный A2A Warmup Pool** (переписка между прогреваемыми аккаунтами) + **Unread-Drop детектор** (`read_rate` упал `>50%` ниже медианы пула на `>=15` отправках → 72ч `cooldown`).

### 2.2 Контур 2: 100% In-House Intent-жилы и `treg` Waterfall (`inhouse-veins-treg`)
- **Новые `$0` и `treg` pay-per-call коллекторы в `leadgen/`:**
  1. `leadgen/dexscreener_leads.py` (**`$0`**): DEXScreener Public API (`60 req/min` Boosts & Paid Ads) — проекты с живым рекламным бюджетом (фильтр ликвидности/объёма от рагпулов) + прямые `t.me/` и X из метаданных токена.
  2. `leadgen/rootdata_leads.py` (**`$0` Free** `1 000 calls/мес`): свежепрофинансированные Web3/AI проекты за 7–30 дней.
  3. `leadgen/treg_apollo_vein.py` (**`treg` pay-per-call**): `apollo.companies.search` (`$0.026`) с фильтрами техстека (`Shopify Plus`, `Klaviyo`, `Triple Whale`, `TikTok Pixel`, `AppLovin`) + выручки/раундов → `apollo.people.search` (**FREE**) по ЛПР (`Founder/CEO/CMO/Head of Growth`) → `apollo.people.bulk_enrich` (`$0.0026/лид`).
  4. **Meta Ad Creative Fatigue (`$0` апгрейд `leadgen/meta_ad_leads.py`):** вычисляем возраст активного видео-креатива (`>21` дня по `start_date`) → сохраняем `creative_fatigue_days` как триггер для копирайта.
  5. **Изоляция `follower_graph` + Апгрейд по `@Dre_Ghost_`:** выносим `follower_graph` в отдельный асинхронный systemd-таймер (убирает `300s` таймаут в основном цикле), добавляем фильтр реальных операторов + активность `<=30д` + `1k–100k` подписчиков + боль в последних постах; добавляем авто-деприоритизацию жил с `0` лидов/ответов за 14д.
- **Обновление `leadgen/contact_waterfall.py` & `app/leadgen_settings.py`:**
  - Каскад: `Free scrape → treg (apollo.bulk_enrich / findymail / treg.people.email.find + verify) → mobile (строго Tier-1 ICP ≥ 85) → WAHA Core ($0 Docker проверка WhatsApp)`.
  - Поднять `daily_budget_cap_usd` до **`$25.00/день`** (с жёстким алертом и graceful degradation).

### 2.3 Контур 3: Стратифицированный A/B тест `@Dre_Ghost_`, мультимедиа и атрибуция `RP100` (`copy-ab-attribution`)
- **Stratified Round-Robin A/B в `app/outreach.py` и `leadgen/outreach_copy.py`:**
  - Внутри *каждого* аккаунта делим новых лидов `Whales EN` 50/50:
    - `Variant A`: текущий `WHALE_PITCH_TEXT` (прямой питч SoftUGC + «Want to see 3 demo reels?»).
    - `Variant B` (`@Dre_Ghost_`): **Ego Break Zero-Pitch Opener** (опора на конкретный пробел: возраст рекламы из Meta Fatigue / последние посты / сайт → вопрос на равных без питча) + мягкий takeaway-follow-up (*«If this isn't a focus right now I'll leave it»*, без needy-фраз).
  - Мультимедиа в TG-цепочке (`q13a`): **Story pre-warm** (Day 0) + **Voice Note + 1 строка текста** на follow-up (без холодных видео-кружочков).
- **Закрытая атрибуция `RP100` (`app/funnel_analytics.py`):**
  - Единая сквозная цепочка `lead_source → segment → variant_key → account_id → read → ai_positive_reply → call_booked (Cal.com webhook) → won ($) → RP100`.
  - Автоматический расчёт весов источников `get_source_roi_weights` для перераспределения квот `leadgen/` (отсекает мусорные жилы, дающие фейки/саппорт).

### 2.4 Контур 4: AI Master Inbox P0 для сеттера (`ai-inbox-p0`)
- **AI Intent Triage + 5/15-мин SLA пуши (`app/inbox.py`, `app/digest.py`, `DialogListPane.tsx`):**
  - При каждом входящем (`apply_incoming`) классифицируем диалог (`hot_positive`, `pricing_question`, `demo_request`, `objection`, `later_ooo`, `not_interested`, `noise`).
  - Горячие прибиваются наверх; `not_interested` → авто-DNC; `later_ooo` → авто-snooze до `return_date + 1d`.
  - **SLA:** 5 мин тишины → жёлтый бейдж в UI; 15 мин → пуш в TG-бот с кнопкой быстрого ответа/клайма.
- **Автотранскрипция 341+ голосовых и видео-кружочков (`app/inbox.py`, `ThreadPane.tsx`):**
  - Используем уже существующие колонки `transcript_text` / `transcript_status` в `messages` + фоновый воркер **Groq `whisper-large-v3-turbo` (`~$0.04/ч`)** + сворачиваемый текст под `VoiceMessagePlayer` и в контексте AI-триажа/поиска.
- **Очередь `🔥 Ghosting Rescue (48–72ч)` + `Send & Snooze (H)` (`app/inbox.py`, `DialogListPane.tsx`, `ThreadPane.tsx`):**
  - Выделенная вкладка/чип для тёплых диалогов, где был позитивный ответ и тишина 48–72ч (вытягивает застрявшие `talking/waiting`), плюс кнопка `[Отправить и напомнить через 48ч ▾]` с авто-отменой при входящем ответе.
- **Human-in-the-Loop AI Reply Co-Pilot (`ThreadPane.tsx`, `/api/dialogs/{id}/ai-draft`):**
  - 1-клик кнопки над полем ввода (`[✨ Draft]` `[📅 The Go на созвон]` `[💰 Не сливать цену]` `[👋 Спокойный бамп]`) — контекст из карточки лида, истории (+ транскрипты) и `cases_bank` SoftUGC.
  - Зашиты правила `@Dre_Ghost_` (**Anti-Needy Guardrail**: запрет `"just checking in"`, `"would love to"`, `"no worries if not"`, запрет сливать прайс до созвона, предположительный переход `"Thu or Fri for a quick 15?"`). Отправляет строго человек.

---

## 3. Волна C2 (Мультиканал: Cold Email `Warmbly`, WhatsApp `WAHA + whatsmeow`, X DM и Trojan 10s демо)

1. **In-House Cold Email через `Warmbly` (MIT OSS, GitHub):**
   - Разворачиваем `warmbly/warmbly` на отдельном локальном порту `softugc-v2` (Docker Compose, встроенный warmup-пул + ротация 15–30 ящиков Gmail/M365 на 5–10 lookalike-доменах `getsoftugc.com` / `trysoftugc.io`, `15–20` писем/ящик/день).
   - Пишем мост `app/email_bridge.py`: авто-пуш email-only лидов (`316` в БД + `207` `direct_x` + `treg_apollo`) в Warmbly + вебхук `EMAIL_REPLY` в `crmtg` с **Global Reply-Stop** (`Email ↔ TG ↔ WA ↔ X`).
   - *Старт прогрева доменов (14–21 день) запускаем параллельно уже в день старта Волны C1.*
2. **WhatsApp non-US (`WAHA Core` + `whatsmeow`):**
   - Поднимаем self-hosted **WAHA Core (`$0` Docker)** для бесплатной проверки `check-exists` мобильных номеров.
   - Подключаем `3–5` прогретых non-US SIM (GCC/MENA, EU, UK) в существующий `app/whatsapp_gateway.py` + вшиваем **US-блок (не слать на `+1`)**, **Reply-to-Send Circuit Breaker (`<35%` → автопауза)** и немедленный стоп на `Error 463`.
3. **In-House X/Twitter DM воркер (`50` DM/день):**
   - Playwright + cookies воркер на `softugc-v2` (`3–5` прогретых X-аккаунтов с 1:1 резидентным прокси, `10–15` DM/акк/день, Poisson jitter, Global Reply-Stop) под `232` `social_manual` + `207` `direct_x_leads` и обновлённый `follower_graph`.
4. **«Троянский конь» (10-сек AI UGC микро-демо для топ-10% Tier-1 китов `ICP ≥ 88`):**
   - Генерация 10-сек сэмпла под продукт кита + **пакетная очередь ручного превью-аппрува в CRM** (`5–15` роликов/день, проверка глазами за 3 мин перед отправкой).

---

## 4. Волна C3 (Опционально после подтверждения) — AEO / AI Search Inbound
- Еженедельный радар ChatGPT (`treg.ai-search.chatgpt.scrape`, `$0.0028/запрос` = `$0.07/нед` на 25 запросов) → поиск Top-10 листиклов без SoftUGC → автономный будничный агент питчит редакторов на включение SoftUGC (с цифрами `183.5M views / 90d`, `13–40x cheaper than clippers`) через наш `Warmbly` + кейс-страницы на `softugc.com`. *(Ждёт явного «да» от владельца.)*

---

## 5. Анти-цели и запреты
- **НЕ** покупать платные подписки Store Leads / BuiltWith / Foreplay / Prospeo / Smartlead / Mentions.so.
- **НЕ** тратить деньги на Telegram Paid Stars (`$0`).
- **НЕ** добавлять публичные каналы/группы или неверифицированные угаданные хендлы в рассылки.
- **НЕ** ломать текущий процесс сеттера по демо-рилсам (`r2_q1`) и не тратить время Волны C1 на коллизии SSE (один сеттер в инбоксе).
- **НЕ** слать холодный WhatsApp на номера США (`+1`).
- **НЕ** трогать `DialogListPane.tsx` без регрессионных Playwright-тестов; не добавлять Redis/Celery в ядро `crmtg` (Warmbly изолирован в своём Docker-стеке).

---

## 6. План воркеров `/swarm` для Волны C1 (Zero File Overlap)
Ветка: `feat/wave-c1-inhouse-scale-inbox` (в отдельном `git worktree`, пишущие воркеры `workspace="share"`, независимый `@verifier` `workspace="inherit"`):
1. `w1-tg-hygiene`: `app/telegram_gateway.py`, `app/accounts.py`, `app/outreach.py` (private-only gate, `getRequirementsToContact` $0 Stars reroute, timeout retry, CIS `+7` EN geo-guard, ban `ImportContactsRequest`, A2A warmup + unread-drop, atomic pending failover, `app/main.py:1295` fingerprint fix) + тесты.
2. `w2-inhouse-veins`: `leadgen/dexscreener_leads.py`, `leadgen/rootdata_leads.py`, `leadgen/treg_apollo_vein.py`, `leadgen/meta_ad_leads.py` (creative fatigue `>21d`), `leadgen/contact_waterfall.py` (`treg` cascade + WAHA hook), `deploy/systemd/crmtg-follower-graph.{service,timer}` + тесты.
3. `w3-copy-ab-rp100`: `leadgen/outreach_copy.py` (`@Dre_Ghost_` Ego Break Variant B + Anti-Needy Guardrail + Story/Voice cadence), `app/funnel_analytics.py` (stratified A/B stats + Cal.com webhook + `RP100` source weights) + тесты.
4. `w4-ai-inbox-p0`: `app/inbox.py` (AI intent triage + Groq Whisper async STT worker on `transcript_text` + Ghosting Rescue query + snooze + `/api/dialogs/{id}/ai-draft`), `app/digest.py` (15m SLA TG push), `frontend/src/components/{DialogListPane,ThreadPane,InboxApp}.tsx` + тесты + Playwright скриншоты.
5. **Stage 2 (Coordinator):** оркестрация в `leadgen/vps_autonomous_replenish.py`, `app/leadgen_settings.py` (`$25/day` cap), новый статический гейт в `scripts/verify.sh` + `scripts/proactive_audit.py` + прогон `@verifier` и `adversarial-skeptic` → парковка в PR + Proof Pack (и Canary=5 Rule 5 превью перед деплоем).
