# Журнал площадок — где мы есть

Что и когда подали, куда выложились, чем кончилось. Только факты: дата,
ссылка, метка, статус. Планы и тексты для подачи — в `GROWTH.md`
(разделы 2, 3¾, Product Hunt), требования каталогов коннекторов — в
`docs/MCP_LISTING.md`.

Правило ведения: подал, опубликовался, получил ответ — строка сразу сюда тем же
днём, с датой. Статус меняешь — старый не стираешь, дописываешь в «Заметки».
Неизвестное пишется как `?`, а не догадкой.

Статусы: `черновик` → `запланировано` / `подано` → `на ревью` → `опубликовано` / `отказ` /
`не подаём`.

## Каталоги и витрины

| Площадка | Статус | Подано | Опубликовано | Ссылка | Метка | Заметки |
|---|---|---|---|---|---|---|
| App Store Connect → Marketing URL | опубликовано | ? | ? | — | `utm_source=appstore` | |
| App Store → Featuring Nominations | подано | 2026-11-02 | — | — | — | Решение приходит пушем из App Store Connect только при «да». Номинировать каждое заметное обновление за 2+ недели. |
| Официальный реестр MCP | опубликовано | 2026-10-16 | 2026-10-16 | registry.modelcontextprotocol.io, `app.athletediary/athlete-diary` | — | Статус active, версия 1.1.0 (проверено 2026-11-02). |
| Каталог коннекторов Claude | опубликовано | ≈2026-10-19 | 2026-12-11 | claude.ai/directory/connectors/athlete-diary | — | На 2026-11-02 писем нет. 2026-12-11: одобрен автоматическим ревью как community connector (письмо «Anthropic MCP Directory Follow-Up»), опубликован владельцем из портала claude.ai/directory/manage/athlete-diary; категория Health & Life Sciences, 16 инструментов, OAuth, URL athletediary.app/mcp. Правки листинга — снова через ревью. Метрики (Used a tool, Tool calls) — в портале, обновляются раз в сутки. Verified-статус — отдельно, см. claude.com/docs/connectors/verification. |
| Каталог приложений ChatGPT | ? | ? | — | — | — | На 2026-11-02 `/.well-known/openai-apps-challenge` отдаёт 404 — секрет `OPENAI_APPS_CHALLENGE` не стоит, домен, видимо, не подтверждали. |
| Glama | не заявлено | — | ? | — | `utm_source=glama` | `/.well-known/glama.json` отдаёт 404 (нет `GLAMA_MAINTAINER_EMAIL`). Сервер может быть подтянут из реестра без нас. |
| AlternativeTo | опубликовано | 2026-10-18 | ≤2026-11-02 | alternativeto.net/software/athlete-diary | `utm_source=alternativeto` | Отмечены альтернативами: Hevy, Strong, Fitbod, JEFIT, FitNotes, Boostcamp, Alpha Progression. |
| Product Hunt | запланировано | 2026-11-03 | 2026-11-05, 11:01 МСК (00:01 PT) | — | `utm_source=producthunt`, `ct=producthunt`, `?start=src_ph` | Галерея: обложка + 5 кадров 1270×760. Мейкер — свой аккаунт (Hunter + Maker). Теги: Health & Fitness, Artificial Intelligence, iOS. После дня — вписать место, апвоуты, визиты. |

## Публикации

| Где | Статус | Дата | Ссылка | Метка | Заметки |
|---|---|---|---|---|---|
| vc.ru, статья №1 (бот) | опубликовано | ≤2026-09-10 | ? | `?start=src_vc_article` | Первый приход по метке — 2026-09-10. |
| vc.ru, статья №2 (приложение) | черновик | — | — | `ct=vc_article2`, `?start=src_vc_article2` | Черновик обновлён 2026-11-02. |

## Поиск

| Что | Статус | Дата | Заметки |
|---|---|---|---|
| Google Search Console, sitemap | подано | ? | С 2026-10-28 по 2026-11-05 в индексе были только ru/en (#942); с 2026-11-05 снова все 8 языков (Google вёл людей на es/pt/de/fr/tr, Bing — «limited crawl capacity»). `/ru` — «просканировано, не проиндексировано» на 2026-11-02. |
| IndexNow (Bing) | работает | 2026-10-31 | Пинг на каждом деплое (#951). |

## Telegram-каталоги

Список и тексты — `GROWTH.md`, раздел 2. Статус подач неизвестен — вписать.

| Каталог | Статус | Подано | Метка |
|---|---|---|---|
| @BotoStore | ? | ? | `?start=src_boto` |
| tgstat.ru/botsuggest | ? | ? | — |
| @tgbotlist | ? | ? | — |
