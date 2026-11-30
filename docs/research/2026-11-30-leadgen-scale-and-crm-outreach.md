# Deep Research: Масштабирование лидогенерации 5x–10x и апгрейд `crmtg` (Outreach, Deliverability, Master Inbox & AI Chat)

**Top-line:** Живой аудит продакшн-БД `softugc-v2` (30.11.2026) показывает, что у SoftUGC не проблема спроса (reply rate `9.4%–24.8%`, `9` сделок `won` на `$14 594`), а **3 системных горлышка**: 100%-я привязка аутрича к Telegram `@username` (теряется `45%` базы с email и `24%` с телефонами при `0` WA-аккаунтов и `0` Cold Email), истощение и баны TG-пула (`pending = 0`, `3/9` аккаунтов мертвы, `238` региональных отказов на `+7` SIM, `83` блока `You can't write`), и утечка тёплого инбокса (`307` лидов в `talking/waiting`, `81` непрочитанный диалог, `345` нерасшифрованных голосовых/кружочков, `0` SLA-алертов и `0` напоминаний). Чтобы пробить потолок от `~48–120` касаний/день до **`1 200–2 300+` касаний/день** и кратно поднять конверсию в созвоны, нужно: (1) подключить высокоинтентные базы с доказанным рекламным бюджетом (DEXScreener Boosts, Store Leads `Shopify Plus + Triple Whale`, Foreplay, 42matters SDK, Telegram Ads + Trojan Horse 10-сек AI UGC микро-демо), (2) развернуть 3-канальный стек (`TG 25–35 Premium + Paid Stars pre-flight` + `Cold Email Smartlead/Instantly` + `WhatsApp non-US`) с глобальным `reply-stop`, и (3) превратить React-инбокс `crmtg` в скоростной AI Master Inbox (AI-триаж + 5-мин SLA, Groq Whisper расшифровка, 1-click 3-way Founder Handoff, Ghosting Rescue, автофейловер пула и закрытая атрибуция `RP100`).

---

## 0. Диагностика живого продакшена `crmtg` (`softugc-v2`, `2026-11-30`)

Прямой read-only аудит `/opt/crmtg/data/crm.db` и логов `crmtg-leadgen` за последние 24ч выявил точные разрывы воронки:

| Метрика / Узел | Живой факт в проде (`2026-11-30`) | Диагноз узкого горлышка |
|---|---|---|
| **Лиды и темп пополнения** | `705` лидов всего; последние 3 дня: `7 / 15 / 34` в день (после пика `93–122` 23–24 ноя); последний прогон `15:46 UTC`: `ingested_total = 0` | `Whales EN — TG` (`C#22`) и `OFM` (`C#21`) стоят с **`pending = 0`** (`sources_exhausted`). Бюджет при этом не исчерпан: потрачено **`$0.31 / $10.00`** за сутки (`$5.73` за 7д; баланс `treg $6.06`, `monid $8.22`). `follower_graph` падает по таймауту `300s`. |
| **Утечка по каналам (Channel Lock-In)** | `has_username = 425` (`60%`), **`has_email = 316` (`45%`)**, **`has_phone = 172` (`24%`)**, `social_manual = 232` (`0` TG, `190` email, `116` phone) + `direct_x_leads.jsonl = 207` | Почти половина уже найденных и квалифицированных фаундеров **вообще не получает касаний**: `0` WA-аккаунтов подключено (`C#20 WA` на `21` лид висит в `draft`), `0` Cold Email-движка, `0` IG/X/LI DM. |
| **Здоровье и утилизация пула аккаунтов** | `6` живых TG (`#27,#30,#33,#39,#40,#43`), `3` мертвы (`#32` frozen, `#34` unauthorized — конфликт 2 IP, `#35` frozen из-за `ImportContactsRequest`); сегодня отправлено `48/120` (`40%`) | 5 из 6 активных аккаунтов — `+7`/`+998` CIS SIM. В `app/outreach.py:6783-6791` накопилось **`238` отказов** (`региональное ограничение`), **`83` отказа** (`You can't write in this chat` — нет pre-flight проверки Stars/Premium), **`41` оборванная цепочка** из-за смерти аккаунта (нет автофейловера). В `app/main.py:1295` голый `TelegramClient` без кастомного отпечатка. |
| **Экономика оффера** | `База Все2`: `21.0%` reply (`354/1689`); `OFM`: `24.8%` (`30/121`); `Whales EN`: `9.4%` (`12/127`, но `read` всего `10.2%!`); `TG Вакансии`: `66.7%` (`6/9`, на паузе); `won = 9` на **`$14 594`** (~`$1 621`/сделка), `on_hold = 6` (`$4 535`) | Оффер SoftUGC бьёт в боль. Главная проблема `Whales EN` — **низкая читаемость (`10.2%`)** и пустая очередь, а не сам оффер. |
| **Инбокс и дожим** | `1 930` диалогов, **`81` непрочитанных**, `90` в `talking` + `217` в `waiting` (**`307` в подвешенном состоянии**); `268` видео-кружочков + `77` голосовых (**`345` медиа без транскрипции**); `4` сниппета, **`0` напоминаний, `0` задач** | Тёплые ответы тонут в хронологическом потоке (`869` входящих на пике 26 ноя). Нет AI-триажа, SLA-пушей (`>5–15 мин`), Ghosting Rescue (`48–72ч`), `Send & Snooze` и 1-клик передачи с бурнера на фаундера. |

```mermaid
flowchart LR
    subgraph Now["Текущий узкий контур (~48–120/день)"]
        S0["28 источников (TG/Meta/X)"] --> F0["Только @tg username (теряем 45% email / 24% phone)"]
        F0 --> T0["6 CIS TG-акк (238 reg-ошибок, 83 блока, 0 Stars/WA/Email)"]
        T0 --> I0["Хронологический инбокс (81 unread, 307 waiting/talking, 0 SLA)"]
    end
    subgraph Target["Целевой контур 5x–10x (1 250–2 300/день)"]
        S1["Intent APIs: DEXScreener + StoreLeads + Foreplay + 42matters + TG Ads + ManyChat"] --> W1["Waterfall: Free -> Prospeo/Findymail -> BetterContact -> Phone/WA/TG"]
        W1 --> R1["Pre-Flight Router: TG Stars/Premium + Smartlead Email + WA non-US + Trojan 10s AI UGC"]
        R1 --> I1["AI Master Inbox: Intent Triage + 5m SLA + Groq STT + 3-Way Founder Handoff + RP100 Loop"]
    end
```

---

## 1. Net-New источники лидов и обогащение (2025–2026)

*(Строгая дельта к уже работающим в `leadgen/` 28 источникам: TG-группы/комменты/ad-spy/channel-graph/TMA, Whop, базовые TikTok/Meta/AppStore, ATS, PH, YC, X/Reddit, LinkedIn/Upwork/HH, IG/X follower graph, ContactOut/LeadMagic/Limadata.)*

### 1.1 Высокообъёмные программные Intent-жилы (с доказанным бюджетом на маркетинг)

| Приоритет | Источник / API | Целевой ICP SoftUGC | Стоимость (2025–2026) | Ожидаемый выход | Ключевой Intent-триггер |
|---|---|---|---|---|---|
| **P0** | **[DEXScreener Public API](https://docs.dexscreener.com/)** (Boosts & Paid Ads) | Crypto / Web3 / TON / DeFi проекты с *живыми* тратами сегодня | **`$0`** (`60 req/min` Boosts/Profiles, `300 req/min` пары) | `500–2 000+` проектов/мес | Покупка бустов (`$50–$500+` Golden Ticker) = 100% доказанный рекламный бюджет + прямые ссылки `t.me/` и X прямо в профиле токена |
| **P0** | **[RootData API](https://www.rootdata.com/)** + **[DefiLlama](https://defillama.com/docs/api)** / **[CoinGecko](https://www.coingecko.com/en/api)** | Свежепрофинансированные Web3/AI стартапы и протоколы перед TGE | RootData: **`$0`** (`1k` calls/мес) / **`$128/мес`** Plus; CoinGecko Basic `$35/мес`; DefiLlama Free / Pro `$300/мес` | `200–800` команд/мес | Свежие раунды за последние 7–30 дней, резкий приток TVL или предстоящий token unlock = острая потребность в UGC-разгоне |
| **P0** | **[Store Leads Pro API](https://storeleads.app/)** | D2C / E-com бренды `$500k+/мес` (US/UK/EU/GCC) | **`$250/мес`** (Pro, безлимитный экспорт + API; Premium `$75` без API) | `3 000–10 000+` верифицированных брендов | Детерминированный фильтр: `Shopify Plus` + **`Triple Whale`** (контракты от `$219` до `$2 500+/мес`) или `Northbeam` + `Klaviyo` + `TikTok/Meta Pixel` |
| **P0** | **[Foreplay Workflow API](https://foreplay.co/)** | D2C / Consumer Apps с «выгоревшими» креативами | **`$149–$175/мес`** (`~10 000` API кредитов/мес; `$0.02/lookup`) | `1 000–3 000` брендов с точным хуком | **Creative Fatigue Signal:** видео-креативы крутятся `>21–45` дней без обновления → идеальный заход «видим ваш ролик крутится 38 дней, сделали 3 свежих AI UGC хука» |
| **P1** | **Google Ads Transparency Center** ([Apify](https://apify.com/) / [SerpApi](https://serpapi.com/)) | YouTube Shorts / Demand Gen / PMax рекламодатели (Prop Trading, Fintech, AI Apps, D2C) | Apify: **`$0.10–$1.19 / 1k` видео-объявлений** (`+$19/мес` Starter); SerpApi от `$40/мес` | `2 000–5 000+` рекламодателей/мес | Фильтр `format=VIDEO` по US/UK/UAE/GCC — забирает YouTube/Google-бюджеты, которых нет в Meta Ad Library |
| **P1** | **[42matters API](https://42matters.com/)** / **[Appfigures API](https://appfigures.com/)** | Consumer AI & Subscription Mobile Apps | 42matters Tiny **`€199/мес`**; Appfigures от **`$9.99/мес`** (кредиты) | `1 000–5 000+` приложений | **SDK-фильтр:** `RevenueCat` + (`AppLovin MAX` / `TikTok Business SDK` / `AppsFlyer`) + рост скачиваний за 30д — отсекает хобби-аппы от масштабируемых UA-покупателей |
| **P1** | **[BuiltWith Pro API](https://builtwith.com/)** | Non-Shopify D2C, Prop Trading, SaaS (UK/UAE/US) | `$295/мес` Basic / `$495/мес` Pro (`~$0.01–$0.05/домен`) | `2 000+` доменов/мес | Сайты с установленными `AppLovin Axon`, `TikTok Pixel`, `Meta CAPI` + `Checkout.com`/`Stripe` |
| **P2** | **TikTok Shop Spy API** ([FastMoss](https://www.fastmoss.com/) / [Kalodata](https://www.kalodata.com/) / [OKData](https://rapidapi.com/)) + **Skool / Stan / Fanbasis** + **SponsorBlock/YT** | TikTok Shop бренды, $10k–$100k+/мес комьюнити и YT-спонсоры | TikTok Top Ads wrapper **`~$0.002/call`**; FastMoss/Kalodata UI `$46–$139/мес` (API Enterprise `$570+`); Skool/SponsorBlock — Playwright/YT API `$0` | `500–2 000`/мес | Реальные продажи на TikTok Shop, платные Skool-комьюнити (`$49–$299 × 200+` мемберов), бренды, спонсирующие `≥3` YouTube-креаторов/мес |

### 1.2 Inbound-Outbound гибриды и «Троянский конь» SoftUGC

1. **[Telegram Ads через Fragment/TON](https://ads.telegram.org/) (снайпинг каналов конкурентов и фаундеров):**
   - Входной порог через TON/Fragment: **`~20 TON`** (`~22 TON` с комиссиями; пол ставки `0.1 TON` CPM) вместо €500–€2 000 у реселлеров.
   - Бенчмарки 2025–2026: B2B/Crypto/Growth CPM **`1.5–5.0 TON`**, CTR **`0.2%–0.9%`**, эффективный CPC **`~$0.05–$0.25`**.
   - Механика: таргет строго на каналы UGC-агентств, медиабайеров, eCom/Prop/TON-фаундеров → ссылка ведёт в `crmtg`-бота / Mini App с оффером *«Бесплатный 10-сек AI UGC хук + аудит усталости рекламы по URL вашего сайта»* → бот забирает `@username`, URL, рекламный бюджет и мгновенно кладёт горячий лид в `crmtg`.
2. **Comment-to-DM с собственной контент-фермы SoftUGC ([ManyChat Pro](https://manychat.com/), от `$15/мес`):**
   - Официальный Meta/TikTok API даёт **`95%–99%` доставляемость**, **`70%–85%` CTR** в DM (против `1%–3%` link-in-bio) и **`12%–20%` конверсию** из комментария в лид.
   - 1–2 разбора вирусных AI UGC-хуков в день на ферме SoftUGC с CTA *«Напиши HOOKS — пришлём промпты + 10-сек демо под твой бренд»* → ManyChat собирает URL + TG/WA → вебхук в `crmtg`.
3. **Trojan Horse: персональное 10-сек AI UGC микро-демо в Step 1 / Step 2:**
   - По бенчмаркам 2025–2026 стандартный холодный текст даёт `1%–5%` reply, а **сигнальный аутрич с персональным видео/микро-демо — `10%–18%+` (до `20%–30%` на Tier-1 ICP)** — рост в **3x–5x**.
   - Для SoftUGC это бесплатное конкурентное преимущество: для Tier-1 лидов (например, Store Leads Shopify Plus + Foreplay ролик `>30д`) генерировать короткий 10-сек AI UGC сэмпл под их лендинг/продукт и отправлять прямо нативным видео/кружочком в TG/WA или превью-GIF в email.

### 1.3 Разбор двух референсов из X (`@RobHoffman_` × StartupCookie и `@Dre_Ghost_`) — 2 дополнительных рычага для SoftUGC

1. **AEO / AI Search Inbound — «Лиды из ChatGPT / Claude / Perplexity на автопилоте» ([`@RobHoffman_` × Barbara / StartupCookie](https://x.com/RobHoffman_/status/2127412825140482139), `$1M/год`, 0 сотрудников):**
   - **Результат кейса:** с нуля трафика сайта вышла на **1–2 созвона/неделю за 3 недели**, а затем на **4–5 авто-забронированных звонков/неделю (`~20/мес`)** напрямую от людей, спросивших ChatGPT/Claude «какое лучшее агентство по ...».
   - **Механика, которую можно развернуть под SoftUGC полностью на агентах:**
     - **Autonomous Listicle & Backlink Outreach Agent (каждый будний день):** проверяет ответы ChatGPT/Claude/Perplexity по денежным запросам (`"best AI UGC agency"`, `"best UGC video production for apps"`, `"TikTok UGC content farm alternatives"`), находит конкретные статьи-листиклы (`Top 10 ...`), которые цитируют LLM, но где нет SoftUGC → сам пишет редакторам по email, предлагает обмен ссылками/экспертной цитатой/кейсом, сам обрабатывает ответы и публикует ответную ссылку.
     - **Autonomous Podcast & Webinar Pitching Agent:** сам питчит фаундера SoftUGC на нишевые подкасты (D2C, Mobile Growth, AI Marketing) с блэклистом VIP-шоу — транскрипты и show-notes подкастов дают сильнейший AEO-авторитет.
     - **Контент-ядро на объективных цифрах + «Reckless Mode with Context Docs»:** LLM цитируют **количественные факты** (`183.5M views in 90 days`, `13–40x cheaper than clippers`, реальные 15-мин интервью с кейс-клиентами + YouTube-разборы + личные статьи фаундера на LinkedIn), а не пустое «мы лучшие». Трекинг видимости в ИИ — через AI Visibility API (в т.ч. `treg` AI visibility / Prompt / Mentions.so).
2. **Охота и закрытие `$25M+` китов без «нужды» ([`@Dre_Ghost_`](https://x.com/dre_ghost_/status/2123926764158058954) — *«cold outreach principles to persuade $25M+ business owners»*):**
   - **Таргетинг для `follower_graph`:** парсить подписчиков **4–6 реальных операторов с выручкой** (не инфо-спикеров), фильтровать: активность за последние `30д`, `1k–100k` подписчиков, bio (`CEO/founder/owner/principal`) и **главный фильтр — последние посты с живой операционной болью** (найм, просадка креативов, узкое горлышко доставки).
   - **X/Twitter Main Inbox DM как 4-й канал аутрича:** у здоровых X-аккаунтов open rate в основном инбоксе **`80%–100%`** — прямо монетизирует лежащие в `crmtg` **`232` `social_manual` + `207` `direct_x_leads.jsonl`**. Математика: `50` гипер-отфильтрованных X DM/день (`1 500/мес`) × `6%` reply (`90`) × `20%` букинг = **`18` созвонов/мес** → `6–7` жирных клиентов.
   - **Психология сообщений для `outreach_copy.py` и AI Co-Pilot (A/B против текущего `WHALE_PITCH_TEXT`):**
     - **Opener («Ego Break», 0 питча):** найти 1 реальный пробел (например, 45 дней крутится один и тот же креатив / нет short-form объёма) и спросить на равных без продажи: *«[конкретный пробел]. Большинство фаундеров на вашем масштабе говорят, что упираются в [боль] — у вас там же затык или в другом?»*
     - **Sell the Call, Not the Service (Probe):** в DM **не сливать** прайс, весь оффер и все ответы на возражения — иначе созвон становится ненужным. На вопрос о цене: *«Чтобы назвать реальную цифру, нужно сначала увидеть ваш текущий сетап — быстрее пройтись за 15 мин на созвоне»*.
     - **«The Go» + Competitor Lever (сразу после подтверждения боли):** *«Мы только что разогнали бренд в вашей нише с X до Y, как только сняли это горлышко. Четверг или пятница удобнее на короткие 15 мин?»* (Предположительное **«когда»**, никогда робкое *«не хотели бы созвониться?»*).
     - **Жёсткий бан «нуждающегося» языка (`Anti-Needy Guardrail`):** запретить в шаблонах и AI Co-Pilot фразы `"just checking in"`, `"would love to hop on a call"`, `"no worries if not"`, `"is there any chance"` (и протестировать замену текущего `VLAD_STEP3_TEXT` *"You're doing me dirty mate... :((("* на спокойный takeaway *"If this isn't a focus right now I'll leave it"* для сегмента `$25M+` китов).

### 1.4 Обновление Enrichment Waterfall (перевод email/веб-лидов в достигаемые контакты)

Вместо дорогого Clay-посредника все 4 провайдера ниже берут **`$0` за невалидные/ненайденные контакты** и идеально встраиваются в `leadgen/contact_waterfall.py`:

| Шаг | Провайдер | Цена / 1 000 валидных Email | Цена / 1 000 мобильных | Match Rate / Роль |
|---|---|---|---|---|
| **0. Бесплатный скрап** | Сайт `/contact`, X/IG bio, Linktree, DEXScreener, GitHub | **`$0`** | **`$0`** | Прямые `@tg`, WA-ссылки и email без трат |
| **1. Дешёвый Email-базис** | **[Prospeo](https://prospeo.io/)** (`$49/мес` = 2k cr) или **[Findymail](https://www.findymail.com/)** (`$49–$99/мес`) | **`$18.50–$24.50`** | `$198–$245` (10 cr) | Основной слой (`<5%` bounce), 90д кеш повторов; дёшево закрывает `direct_x_leads` и `StoreLeads` |
| **2. Каскадный добой Email** | **[BetterContact](https://bettercontact.rocks/)** (20+ источников) или **[FullEnrich](https://fullenrich.com/)** (25+ источников) | **`$49–$55`** (catch-all бесплатно) | `$199–$499` | Вызывать **только на промахи шага 1** → поднимает общий email match rate до **`80%–95%`** |
| **3. Топ-воронка (дешёвые списки)** | **Apify Apollo Scrapers** (`$19/мес` Starter + актор) | **`$1.00–$2.50 / 1k` сырых** | — | Сверхдёшевый добор ЛПР (Head of Growth, CMO, Founder) по доменам из Store Leads / 42matters |
| **4. Phone → WA / TG (только Tier-1)** | Self-hosted **[WAHA Core](https://waha.devlike.pro/)** (`$0` Docker на VPS) + изолированный TG `importContacts` | — | **`$0`** за проверку WA/TG | Мобильные тянуть **строго для Tier-1 ICP** (из-за цены 10 cr). Каждый мобильный прогонять через WAHA (`check-exists`) — закрывает слепую зону приватности TG (`20%–60%` match rate) и открывает GCC/MENA/EU WhatsApp. |

---

## 2. Масштабирование отправки 5x–10x и антибан (160 → 1 250–2 300+ касаний/день)

Разгонять существующие 6–8 TG-аккаунтов выше 25–30 холодных DM/день гарантированно убьёт пул. Безопасная архитектура 2025–2026 — **3-канальный стек с жёсткими per-asset лимитами и единым `Global Reply-Stop`**:

| Канал | Сейчас в `crmtg` | Целевой стек (5x–10x) | Безопасный cap / единицу | Бюджет инфры/мес | Ожидаемый Reply Rate |
|---|---|---|---|---|---|
| **Telegram (MTProto / Telethon)** | 6 живых CIS акк (~48–120/день) | **25–35 прогретых Premium-акк (EU/US/Tier-1 SIM + селективно `+888`)** = **500–800/день** | **20–25** холодных DM/акк (`≤30` потолок); `send_message_by_phone` убрать с рабочих аккаунтов или держать на расходниках `≤3–5/день` | `~$125–175` (Premium) + `~$125–250` (1:1 sticky res/mobile proxy) + SIM/eSIM | `8–15%` текст → **`18–32%`** voice/кружок → **`35–45%`** story reply |
| **Cold Email ([Smartlead](https://www.smartlead.ai/) / [Instantly](https://instantly.ai/) + GWS/MS365)** | **0/день** (`316` email в БД + `207` `direct_x` не тронуты!) | **30–60 ящиков на 10–20 вторичных доменах** = **600–1 200/день** | **15–20** холодных/ящик/день (`≤100–150/домен`, никогда главный `softugc.com`) | `$94–107/мес` (API) + `~$180–500/мес` (ящики) + `$150/год` домены | `2–5%` база, `7–12%` топ-квартиль |
| **WhatsApp (`whatsmeow` non-US + Coexistence)** | **0 акк подключено** (`21` WA-лид в draft, `172` телефонов) | **3–5 прогретых non-US SIM (EU/UK/MENA/LATAM)** = **150–300/день** | `20–40` (свежие `<30д`), `80–150` (зрелые `>30д`) при строгом **Reply-to-Send ≥30–40%** | `~$30–100/мес` (SIM + 1:1 res proxy) | Высокий в GCC/MENA/EU |
| **ИТОГО Multichannel Waterfall** | **~48–120/день** | **1 250–2 300 касаний/день** | Per-asset caps + Global Reply-Stop | **`~$600–1 150/мес`** | **`15–28%` совокупный reply**, **`+55–65%` к встречам** (`8 → 21` встреч / `1k` лидов) |

### 2.1 Telegram 2025–2026: Paid Messages (Stars), `ContactRequirePremium` и лечение потерь

Прямо сейчас `crmtg` потерял **`83` сообщения** на `You can't write in this chat` и **`238` сообщений** на `региональное ограничение`, а `#35` заморозился от `ImportContactsRequest`. Что нужно внедрить по официальной спецификации MTProto ([core.telegram.org](https://core.telegram.org/method/users.getRequirementsToContact)):

1. **Pre-Flight Bulk Check (`users.getRequirementsToContact#d89a83a3`):**
   - До постановки лида в кампанию пакетно запрашивать требования контакта и сохранять флаг на лиде:
     - `requirementToContactEmpty` → обычный пул.
     - `requirementToContactPremium` → маршрутизировать **строго на Telegram Premium аккаунты** (устраняет мгновенные отказы на фаундерах с включённым фильтром).
     - `requirementToContactPaidMessages(stars_amount)` → платный DM в Stars (`allow_paid_stars` в `messages.sendMessage`; обработка `403 ALLOW_PAYMENT_REQUIRED_%d` и `406 ALLOW_PAYMENT_REQUIRED`).
   - **Экономика Paid Stars для SoftUGC:** 100 Stars стоят **`~$1.99`** через сторы (и дешевле через Fragment без 30% комиссии). Получатель забирает 85% (`~$0.013/Star`) и может **вернуть Stars в 1 клик** при ответе. Для Tier-1 китов (`ICP ≥ 80`, чек `$3k–$15k+`) автооплата до **`50–100 Stars` (`$0.70–$2.00`)** покупает гарантированный вход в чистый инбокс без конкуренции со спамерами. При `stars > 100` или низком ICP — авто-перевод в **Cold Email / WhatsApp**.
2. **Лечение 3 причин смертей и отказов в `crmtg`:**
   - **Гео-выравнивание SIM + Proxy (1:1):** убрать кросс-бордерный спам с `+7`/`+998` на US/EU/GCC китов (`238` региональных отказов!) — перевести EN/GCC-пул на физические EU/UK/US/UAE SIM/eSIM с 1:1 sticky residential/mobile прокси того же гео (+ селективно Fragment `+888` для Web3, помня, что `+888` **не даёт** иммунитета от `@SpamBot`).
   - **Запрет `ImportContactsRequest` на боевых аккаунтах:** заморозка `#35` доказала вживую, что `send_message_by_phone` опасно гонять с основных outreach-аккаунтов — вынести phone-import на одноразовые расходники или заменить маршрутизацией на **WhatsApp / Email**.
   - **Запрет двойного IP на сессии (`#34` `unauthorized`) и фикс голого `TelegramClient` в `app/main.py:1295`:** жёсткий lease-lock на сессию + обязательная передача `device_model`/`system_version`/`app_version` на всех клиентах (включая RO).
   - **A2A Warmup Pool (14–21 день) + Unread-Drop (Shadow-ban) детектор:** автоматическая переписка между прогреваемыми аккаунтами (текст + реакции + контакты), плюс алерт и 72ч `cooldown`, если 48ч `read_rate` аккаунта падает на `>40–60%` ниже медианы пула.
3. **Высококонверсионные форматы (бэкенд в `crmtg` уже готов!):**
   - В `app/outreach.py` уже есть `ReadStoriesRequest`/`SendReactionRequest`, а в `app/telegram_gateway.py:3019-3020` — `voice_note` и `video_note`!
   - Поднять конверсию на тех же лидах: **Day 0** Story view/reaction (`35–45%` response) → короткий Step 1 → **Day 4** 15–25с видео-кружок (или 10с AI UGC демо) для Tier-1 (`18–32%` reply) → **Day 8** 30с voice note + 1 строка текста → **Day 12** мягкий breakup.

### 2.2 WhatsApp 2025–2026: критический блокер США и правила выживания `whatsmeow`

1. **Официальный WhatsApp Cloud API — ЗАБЛОКИРОВАН для холодного маркетинга в США:** с 1 апреля 2025 Meta приостановила доставку Marketing-шаблонов на `+1` номера (`Error 131049`), а с 1 июля 2025 перешла на per-message биллинг (`~$0.025` Marketing NA, Utility бесплатно внутри 24ч CSW) + динамический frequency capping ([developers.facebook.com](https://developers.facebook.com/docs/whatsapp/pricing)).
   - **Использование Coexistence (Business App + Cloud API на одном номере):** идеально для бесплатной ручной переписки и тёплых диалогов/inbound, **НЕ** для холодного US-бласта.
2. **Неофициальный `whatsmeow` (уже есть в `app/whatsapp_gateway.py`):**
   - Фокусировать строго на **non-US рынки** (GCC/MENA — UAE/SA, EU, UK, LATAM, CIS), где WhatsApp — главный деловой канал.
   - Обязательные антибан-гейты: 1:1 residential/mobile proxy в стране SIM, Poisson jitter `45–180с`, **Reply-to-Send Circuit Breaker** (автопауза номера при падении доли ответов `<30–40%` на холодной волне!) и немедленный стоп при ошибке протокола `463`.

### 2.3 Cold Email + True Multichannel Waterfall

- **Стек:** **Smartlead Pro (`$94/мес`, API + webhooks, 90k писем/мес)** или **Instantly Hypergrowth (`$107/мес`, 125k писем)** + 25–50 ящиков GWS/MS365 на 8–18 lookalike-доменах (`getsoftugc.com`, `trysoftugc.io` — никогда `softugc.com`!).
- **Правила Microsoft (с 5 мая 2025) + Google/Yahoo:** строгий `SPF + 2048-bit DKIM + DMARC`, `RFC 8058 One-Click Unsubscribe`, spam-жалобы `<0.3%`, иначе жёсткий server-level отказ **`550 5.7.515`** (даже не в спам!). Прогрев ящиков 14–21 день, cap `15–20` писем/ящик/день.
- **Каскад (Waterfall) + Global Reply-Stop:**
  `Day 0 Cold Email` → `Day 1 TG Story View` → `Day 2 TG DM (с отсылкой к письму)` → `Day 5 TG видео-кружок / WA (non-US)` → `Day 8 Email bump + TG Voice` → `Day 12 Breakup`.
  Вебхук ответа в любом канале (`Smartlead EMAIL_REPLY` / `telegram_gateway` / `whatsapp_gateway`) **мгновенно гасит все остальные каналы по `lead_id`**.

---

## 3. Улучшение `crmtg`: Master Inbox, чаты, AI Co-pilot и аналитика (Benchmark 2025–2026)

Сравнение текущего React-инбокса (`InboxApp`, `DialogListPane`, `ThreadPane`, `ClientContextPanel`) с лидерами рынка (**Smartlead Master Inbox, HeyReach Unibox, Salesforge Primebox, TimelinesAI, Periskope, Cooby, Kommo, Front, Close, Instantly, Attio**) выделяет 9 апгрейдов с максимальным ROI под Python + SQLite + SSE + React:

| Приоритет | Фича для `crmtg` | Референс рынка и бенчмарк эффекта | Реализация в `crmtg` (без тяжёлой инфры) |
|---|---|---|---|
| **P0** | **AI Intent Triage + 5/15-мин SLA алерты** | MIT/HBR/Chili Piper: ответ за **≤5 мин даёт 21× выше квалификацию** (78% покупают у первого). Паттерн Smartlead + Kommo Triggers Widget | В `apply_incoming` классифицировать входящее (`hot_positive`, `pricing_question`, `demo_request`, `objection`, `later_ooo`, `not_interested`, `noise`). Горячие наверх в `DialogListPane`; если нет ответа `>5м` — жёлтый бейдж, `>15м` — пуш в TG-бот с кнопкой быстрого ответа/клайма. `not_interested` → авто-DNC; `later_ooo` → авто-snooze на `return_date + 1d`. |
| **P0** | **Автотранскрипция голосовых и видео-кружочков (Groq Whisper Turbo)** | TimelinesAI + Kommo AI. Цена **Groq `whisper-large-v3-turbo`**: **`~$0.04/час`** (`$4/мес` за 100 часов!). В проде уже **`345`** нерасшифрованных voice/video_note | Фоновый воркер при скачивании `voice`/`video_note` сохраняет `transcript_text` в `messages`, выводит сворачиваемый текст прямо под `VoiceMessagePlayer` в `ThreadPane` и скармливает его в AI-триаж, поиск и AI-драфты. |
| **P0** | **Grounded AI Reply Co-Pilot (`ThreadPane`)** | Salesforge Primebox + Respond.io AI Assist. Ускоряет ответы в 3–5× при жёстком соблюдении тона SoftUGC | Кнопки над `#reply-text`: `[✨ Draft]` `[📅 На созвон]` `[🎬 3 демо-рилса]` `[💰 Прайс]` `[👋 48ч бамп]`. Промпт собирает карточку лида + историю (+ транскрипты) + `cases_bank` SoftUGC (строгий запрет `CreatorOS`). Вставляет редактируемый драфт. |
| **P0** | **Очередь `🔥 Ghosting Rescue (48–72ч)` + `Send & Snooze (H)`** | Front `Send & Snooze` + Close Smart Views + Cooby (`Needs Reply` vs `Awaiting Reply`). В проде сейчас **`307`** лидов зависли в `talking/waiting` и `0` reminders! | Отдельный Smart View для тёплых лидов, которые ответили позитивно и пропали после нашего сообщения на 48–72ч. Кнопка `[Отправить и напомнить через 48ч ▾]` — автоматически отменяет snooze при входящем ответе лида. |
| **P1** | **1-Click SDR → Founder 3-Way TG Group Handoff** | Убирает 30–50% потери импульса при «напиши нашему фаундеру `@timofei`» | Кнопка «🤝 Передать фаундеру» вызывает Telethon `CreateChatRequest(users=[prospect, founder], title="{Company} × SoftUGC")` + постит 3-строчный тёплый контекст. При **`UserPrivacyRestrictedError`** (частый запрет на добавление в группы) автоматом создаёт группу SDR+Founder, берёт `ExportChatInviteRequest` и кидает приватный инвайт в 1:1 DM. |
| **P1** | **Account-Pool Health Matrix + Автофейловер очереди** | Smartlead / HeyReach. В проде `41` цепочка умерла из-за деавторизованных аккаунтов и `3/9` аккаунтов мертвы | Таблица здоровья пула (`read_rate 7d`, `positive_reply %`, `SpamBot/PeerFlood`, proxy GEO). Автопауза при 3 ошибках / `PeerFlood` / падении `read_rate` на `>60%` ниже медианы + атомарный SQLite-переброс `pending` (`current_step=0`) на здоровые аккаунты с соблюдением лимитов. |
| **P1** | **Sticky `Reply-As` Bar + полные горячие клавиши (`R`, `A`, `H`, `Cmd+K`)** | HeyReach Unibox + Superhuman. Исключает случайный ответ не с той персоны на 10–50 аккаунтах | Цветная плашка над композером (`Reply as @vlad · 🟢 14/20`) с блокировкой случайного переключения аккаунта + быстрые клавиши (`R` ответить, `H` snooze, `A` AI-драфт, `Cmd+K` палитра действий). |
| **P2** | **Collision Detection (SSE) + Внутренние `@mention` заметки** | Front + Respond.io + Periskope — необходимо, как только в инбоксе работают `2+` клоузера | Эфемерные SSE-события `presence:viewing` / `presence:typing` (TTL 15с) через существующий `app/events.py` + `claimed_by_user_id` + жёлтые внутренние заметки прямо внутри ленты чата. |
| **P2** | **Стратифицированный A/B/C тест + Закрытая атрибуция (`RP100`) → `leadgen/`** | Instantly (равномерное распределение вариантов *внутри каждого аккаунта*, чтобы не мерить здоровье аккаунта вместо текста) + Attio RevOps Loop | Round-robin `variant_key` per `(campaign_id, account_id)`, оптимизация строго по **AI Positive Reply Rate** и **Revenue per 100 Contacted (`RP100`)**, webhook Cal.com/Calendly → автостадия `call_booked`, и автоматическая переброска квот `leadgen/` в самые доходные жилы. |
| **P2** | **Богатый композер: запись видео-кружка (`video_note=True`) + полка 3 демо-рилсов + отложенная отправка по TZ лида** | Видео в аутриче даёт `10–16%` (до `30%`) reply и `3–7%` букингов vs `<1%` текст; voice notes `12–22%` | В браузере `MediaRecorder` → FFmpeg 384×384 MP4 → Telethon `video_note=True` (уже поддерживается в `telegram_gateway.py`!), быстрый пикер кейс-рилсов SoftUGC + `[Отправить завтра в 09:30 по TZ лида]` (с автоотменой при ответе). |

---

## 4. Открытые вопросы и пробелы (Remaining Gaps)

1. **Эмпирический ROI Telegram Paid Messages (Stars):** публичных датасетов конверсии платных Star-DM vs бесплатных на 2025–2026 нет — экономика подтверждена официальными курсами (`~$0.013–$0.02/Star`), но реальный reply rate нужно промерить на Canary-выборке из 30–50 Tier-1 фаундеров.
2. **Reseller-ящики Cold Email (`$2–$3.5/ящик`, Maildoso/Primeforge/ScaledMail) vs официальные GWS/MS365 (`$6–$12/ящик`):** сравнение реального inbox placement rate в Gmail/Outlook 2025–2026 не вошло в лимит поисков; безопаснее начинать с официальных GWS/MS365 на lookalike-доменах.
3. **Не-американские тарифы WhatsApp Cloud API (UAE/UK/EU) после июля 2025 и parity `whatsmeow` группового хендоффа:** перед включением Cloud API в MENA/EU стоит скачать актуальный CSV-рейткард Meta; для `whatsmeow` проверить fallback `GetGroupInviteLink` при закрытой приватности групп.
4. **Проверка версии Telethon в `.venv` на `softugc-v2`:** в `requirements.txt` стоит `telethon>=1.45.0`; перед написанием кода Paid Stars нужно проверить наличие `GetRequirementsToContactRequest` / `allow_paid_stars` в установленном TL-слое.
5. **Точные API-цены Crunchbase / Wellfound / F6S и AppLovin direct creative library:** не добирались в этом цикле, так как DEXScreener (`$0`), RootData (`$0–$128`), Store Leads (`$250`), Foreplay (`$149`) и 42matters (`€199`) уже перекрывают все ключевые вертикали SoftUGC с запасом.
