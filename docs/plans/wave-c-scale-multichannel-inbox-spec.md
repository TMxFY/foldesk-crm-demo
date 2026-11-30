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

## Interfaces
- `leadgen/dexscreener_leads.py`: `collect_dexscreener_leads(output_path, seen_path, *, limit=40, min_liquidity_usd=25000.0, min_volume_24h_usd=15000.0, http_get_fn=None) -> dict`
- `leadgen/rootdata_leads.py`: `collect_rootdata_leads(output_path, seen_path, *, limit=40, max_age_days=30, min_raise_usd=500000.0, http_get_fn=None, http_post_fn=None) -> dict`
- `leadgen/treg_apollo_vein.py`: `collect_treg_apollo_leads(output_path, seen_path, *, limit=40, verticals=None, allow_paid=True, treg_fn=None, budget_guard_fn=None, cost_record_fn=None) -> dict`
- `leadgen/meta_ad_leads.py`: `compute_creative_fatigue_days(start_date_raw, *, now_utc=None) -> int | None`
- `leadgen/follower_graph_leads.py`: `score_operator_follower_pain(profile, recent_posts=None, *, now_utc=None) -> dict` + standalone CLI + `deploy/systemd/crmtg-follower-graph.{service,timer}`
- `leadgen/waha_client.py`: `check_whatsapp_exists(phone, *, base_url=None, api_key=None, session="default", http_get_fn=None, timeout=5.0) -> dict`, `batch_check_whatsapp_exists(phones, ...) -> dict`
- `app/tg_outreach_guards.py`: `classify_account_sim_geo`, `is_account_geo_allowed_for_campaign`, `is_private_human_tg_target`, `evaluate_contact_requirement` (`$0` Paid Stars), `is_phone_direct_allowed_on_account`, `failover_dead_account_pending`, `build_account_pool_health_matrix`, `detect_and_cooldown_unread_drop`, `plan_a2a_warmup_pairs`
- `leadgen/outreach_copy.py`: `ANTI_NEEDY_BANNED_PATTERNS`, `has_needy_language`, `build_egobreak_whale_sequence` (`Variant B` `@Dre_Ghost_`)
- `app/funnel_analytics.py`: `compute_stratified_ab_report`, `record_calcom_booking`, `compute_rp100_and_source_weights`
- `app/ai_inbox.py`: `ensure_ai_inbox_columns`, `classify_incoming_intent`, `apply_intent_side_effects`, `maybe_auto_transcribe_message`, `generate_grounded_reply_draft`, `find_hot_sla_breaches`
- `app/warmbly_bridge.py`: `enqueue_leads_to_warmbly`, `handle_warmbly_webhook`, `global_stop_all_channels_for_lead`
- `app/x_dm_worker.py`: `load_x_dm_candidates`, `build_x_dm_preview`, `run_x_dm_wave`
- `leadgen/trojan_demo_queue.py`: `enqueue_trojan_candidate`, `list_trojan_preview_queue`, `decide_trojan_item`
- API routes (`app/main.py`): `GET /api/accounts/health-matrix`, `POST /api/accounts/{id}/failover`, `POST /api/dialogs/{id}/ai-draft`, `POST /api/dialogs/{id}/send-snooze`, `GET /api/analytics/ab-rp100`, `POST /api/webhooks/calcom`, `POST /api/webhooks/warmbly`, `GET /api/x-dm/queue`, `POST /api/x-dm/preview`, `GET /api/trojan/preview-queue`, `POST /api/trojan/{id}/decision`.

## Deletions
- **Удалить / заблокировать** вызов `ImportContactsRequest` (`send_message_by_phone`) с боевых outreach-аккаунтов (`#35` заморозился именно из-за него; разрешено только при `access_scope == "phone_disposable"`).
- **Удалить / запретить** назначение российских `+7` SIM на `Whales EN` / `GCC` кампании без явного override (`5.5%` vs `22.7%` у `+90`).
- **Удалить** голый `TelegramClient(...)` без отпечатков устройства в `app/main.py:1295`.
- **Деприоритизировать** (авто-скип на 14д) старые жилы с `0` лидов и `0` ответов, а также исключить `follower_graph` из синхронного 3ч таймера (вынос в `crmtg-follower-graph.timer`).
- **Анти-цели (не добавлять):** платные SaaS-подписки Store Leads/BuiltWith/Foreplay/Prospeo/Smartlead/Mentions.so, автооплата Telegram Paid Stars (`$0`), каналы/группы в таргете, ломка процесса сеттера по кастомным демо (`r2_q1`), коллизии SSE в Волне C1, холодный WhatsApp на `+1` США.

## Worker Ownership
12 параллельных пишущих воркеров (`workspace="share"`, строго нулевое пересечение файлов) + `verifier` и `monitor` (`workspace="inherit"`, read-only):
1. `dexscreener-vein`: `leadgen/dexscreener_leads.py`, `tests/test_wave_c_dexscreener.py`
2. `rootdata-vein`: `leadgen/rootdata_leads.py`, `tests/test_wave_c_rootdata.py`
3. `treg-apollo-vein`: `leadgen/treg_apollo_vein.py`, `tests/test_wave_c_treg_apollo.py`
4. `meta-fatigue-follower`: `leadgen/meta_ad_leads.py`, `leadgen/follower_graph_leads.py`, `deploy/systemd/crmtg-follower-graph.{service,timer}`, `tests/test_wave_c_meta_fatigue_follower.py`
5. `waterfall-waha`: `leadgen/waha_client.py`, `leadgen/contact_waterfall.py`, `deploy/waha/docker-compose.yml`, `tests/test_wave_c_waterfall_waha.py`
6. `tg-hygiene-failover`: `app/tg_outreach_guards.py`, `app/telegram_gateway.py`, `app/accounts.py`, `tests/test_wave_c_tg_hygiene_failover.py`
7. `outreach-wiring`: `app/outreach.py`, `app/main.py`, `tests/test_wave_c_outreach_wiring.py`
8. `copy-ab-rp100`: `leadgen/outreach_copy.py`, `app/funnel_analytics.py`, `tests/test_wave_c_copy_ab_rp100.py`
9. `ai-inbox-backend`: `app/ai_inbox.py`, `app/inbox.py`, `app/digest.py`, `tests/test_wave_c_ai_inbox.py`
10. `ai-inbox-frontend`: `frontend/src/components/{AiCopilotBar,ThreadPane,DialogListPane,OutreachV7}.tsx`, `frontend/src/{api,types}.ts`, `frontend/src/hooks/useInboxStore.ts`, `frontend/src/styles/inbox-v2.css`, `app/static/inbox-v2/`
11. `multichannel-c2-engines`: `deploy/warmbly/docker-compose.yml`, `app/warmbly_bridge.py`, `app/whatsapp_gateway.py`, `app/x_dm_worker.py`, `leadgen/trojan_demo_queue.py`, `tests/test_wave_c2_multichannel.py`
12. `replenish-gates`: `app/leadgen_settings.py`, `leadgen/vps_autonomous_replenish.py`, `scripts/verify.sh` (Gate AA), `scripts/proactive_audit.py`, `tests/test_wave_c_orchestrator_and_gates.py`
13. `verifier` (read-only `inherit`): холодная проверка `bash scripts/verify.sh`, `proactive_audit.py --self-test`, Playwright UI, adversarial skeptic audit на пустые трубы.
14. `monitor` (read-only `inherit`): `swarm_monitor` watchdog.

## Verification
- Каждый пишущий воркер гоняет целевые `pytest` (или `npm run typecheck && npm run build`) на своей `share`-ветке и коммитит.
- После последовательного слияния всех 12 веток в `feat/wave-c-inhouse-scale-inbox` запускается холодный `@verifier`:
  - Полный `bash scripts/verify.sh` (Gates A–AA, `proactive_audit.py --self-test`, frontend typecheck/build, полный `pytest`) → `exit 0`.
  - Playwright проверка новых UI-компонентов + визуальная инспекция скриншота.
  - Cross-Family diff-ревью (`mozg-ask` / холодный ревьюер) + закрытие всех `P0/P1`.
  - Парковка в PR + Proof Pack (`git diff origin/main --stat`, Canary=5 Rule 5 превью, zero push to `main` без прямого приказа).

---

## 5. Декабрьская конфигурация запуска (Locked A1–A4 + Maritime x-sidecar)

Зафиксировано решениями владельца `A1–A4` (`2026-11-30`) поверх PR #11 как боевой стартовый контур на декабрь — **3 активных мессенджера (`Telegram + WhatsApp non-US + X Blue через Maritime x-sidecar`) при полном отключении Cold Email (`$0`) до февраля**.

### Зафиксированные решения (`A1–A4`)
- **`A1` — Пакет «Старт-тест» (Декабрь, без Cold Email):**
  - Разово на старте: **`~$110–200`** (`8` новых TG не-VoIP + `2` WA non-US SIM + `3` X aged).
  - Ежемесячно: **`~$225–355/мес`** (`10` TG Premium `$40`, `3` X Blue `$24`, `2` WA SIM `$10`, `treg` `$150–250` при капе `$5–10/д`, Groq Whisper `$2–5`, NodeMaven `$0–20`; VPS `softugc-v2` / Maritime VM / `crmtg` / LLM / R2 / `WAHA Core` / `x-sidecar` = `$0`; Cold Email / `Warmbly` = `$0` до февраля).
  - Подробная смета и Day 1 runbook: `docs/plans/december-launch-budget-and-runbook.md`.
- **`A2` — Гео-микс Telegram-пула (`10` TG Premium, `0` `+7` в EN/GCC):**
  - `4` US/UK + `4` EU/TR (отлёга `3–6+` мес, строго не-VoIP) + действующий `+90` (`TR`) + бесплатный `+995` партнёра (`GE`).
  - В `app/tg_outreach_guards.py` префикс `("995", "GE")` классифицируется как non-CIS и разрешён для `Whales EN` и `GCC`; `+7` и `+375` остаются `CIS` и заблокированы для EN/GCC. В `OutreachV7.tsx` Account-Pool Health Matrix `GE` отображается зелёным non-CIS бейджем наравне с `TR`/`EU`/`US`.
- **`A3` — X / Twitter DM на Maritime `x-sidecar` (`3` X Blue акка):**
  - `3` aged-аккаунта (`2018–2022`, email + 2FA) с подпиской **X Blue / Verified** (`3 × $8/мес`) + pre-warm (просмотр профиля + лайк свежего поста) + `@Dre_Ghost_` Ego Break opener (`<= 15` DM/акк/день, `<= 50` DM/день, Poisson jitter).
  - Локальный headless Playwright в `app/x_dm_worker.py` **отключён по умолчанию** (fail-closed; включается только явным `CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT=1`).
  - Вся браузерная работа вынесена в отдельный stateless-контейнер `deploy/x-sidecar/` на **Maritime VM** по канону `SOFTUGC/deploy/magos-sidecar/`: `Xvfb` + headed Chromium (`headless=False`, `--disable-blink-features=AutomationControlled`), персистентные `.browser-profiles/{account_id}`, 1:1 sticky `NodeMaven` прокси, одноразовый ручной логин через loopback `noVNC` (`127.0.0.1:6080`), **0 обходов CAPTCHA/Arkose/Cloudflare** (`HTTP 409 session_expired` / `challenge_blocked` стопает только один аккаунт без падения волны). Инструкция: `deploy/x-sidecar/README.md`.
- **`A4` — Отключение Cold Email (`Warmbly`) до февраля (`$0`) и 3-канальная маршрутизация:**
  - `CRMTG_COLD_EMAIL_ENABLED` по умолчанию `0` (`is_cold_email_enabled() == False` в `app/outreach.py`, `leadgen/contact_waterfall.py`, `leadgen/vps_autonomous_replenish.py`); Docker-стек `deploy/warmbly/` не запускается.
  - Приоритет маршрутизации в `contact_waterfall.py` и фоллбэка при `TG Paid Stars` (`$0` Stars):
    1. `telegram_dm` (подтверждённая личка `Private-DM-Only`),
    2. `whatsapp_non_us` (non-US номер, проверен через `$0` `WAHA Core`, жёсткий блок `+1` США, `Error 463` стоп, Reply-to-Send `<35%` breaker),
    3. `x_dm_sidecar` (валидный X handle → очередь Maritime `x-sidecar`),
    4. Если у лида остался только email — `messenger_bridge_enrichment` (дожим на поиск X/WA/личного TG) + `email_backlog` (0 вызовов Warmbly). В феврале Cold Email включается флагом `CRMTG_COLD_EMAIL_ENABLED=1` без переписывания кода.

### Дополнительные контракты и гейты декабрьской сборки
- **Maritime `x-sidecar` (`deploy/x-sidecar/`):** `GET /healthz`, `GET /health`, `POST /v1/accounts/{account_id}/open-login`, `POST /v1/dm/send`, `POST /v1/dm/poll-replies` (входящий поллинг `x.com/messages` → авто-триггер `Global Reply-Stop`), `POST /v1/browser/restart`, `AdaptiveRateLimiter` + soft-restart (`03:30 UTC` / RSS `> 1.5 GiB`).
- **`crmtg` адаптер (`app/x_dm_worker.py`, `app/main.py`):** `send_x_dm_via_maritime_sidecar`, `verify_x_sidecar_report_auth` (`Bearer` / `X-Sidecar-Signature: sha256=...`, fail-closed `503`/`401`), `record_x_dm_sidecar_report`, `POST /api/x-dm/report` (`sent` / `replied` / `failed` / `session_expired` / `challenge_blocked`).
- **Статический Gate AB (`scripts/verify.sh`):** проверяет non-root `USER softugc`, loopback-бинды `127.0.0.1:8821` и `127.0.0.1:6080`, `headless=False`, отсутствие CAPTCHA-bypass библиотек, выключенный по умолчанию локальный X Playwright, гейт `CRMTG_COLD_EMAIL_ENABLED` и маппинг `("995", "GE")`.
