# Aura TMA Backend — 2.6.1 staging

Восстановленная версия на основе присланного кода v2.6. **Не полноценный production-релиз.** Рабочий Render и frontend не изменены.

## Возможности этого этапа
* Telegram HMAC initData, одноразовый обмен на серверную сессию, Redis rate limiting.
* PostgreSQL: квота, изображения, защищённое получение PNG владельцем, HD-кредиты, заказы.
* Генератор Cloudflare Workers AI FLUX.1 schnell (4 шага). В staging: максимум 5 попыток за любые 24 часа, 300 попыток всего, 150 МиБ данных изображений. Лимит хранится в PostgreSQL, не обнуляется Redis; даже неуспешный вызов провайдера учитывается. Генерация выключена по умолчанию.
* XTR: 35 ★ за снятие WM конкретного стикера; 5 HD за 149 ★, 15 HD за 399 ★; выключено до подтверждения готовности.
* Оплата после successful_payment, серверный pre-checkout, idempotency, refund/clawback. Несопоставленные платежи требуют ручной сверки payment_exceptions.
* Rewarded S2S только при подключённом провайдере, справочный KB и сохранение тикетов. Операторское оповещение не подключено.
* Drops, Raids, Guilds, подписки, B2B, выплаты рефералам и создание стикерпаков ещё не готовы; их реальные оплаты запрещены. Внутренний referral ledger не является Telegram Stars балансом.
* Код schema.sql рассчитан на новую БД. Для существующей базы требуется отдельная миграция/резервная копия.

## Railway
1. Создать отдельный тестовый сервис, подключить эту ветку, Root Directory = /, Dockerfile в корне. Healthcheck /health.
2. Добавить PostgreSQL 16 и Redis 7. Не использовать старую production-БД. Создать отдельную роль aura_app без прав администратора: используя временный migration service на том же образе, запустить `python -m app.migrate` с ADMIN_DATABASE_URL и DATABASE_URL (роль aura_app, собственный случайный пароль). В обычном API сервисе ADMIN_DATABASE_URL отсутствует.
3. Передать DATABASE_URL и REDIS_URL через Variables; BOT_TOKEN и TELEGRAM_WEBHOOK_SECRET добавлять только в Railway, не в GitHub/чат. PUBLIC_BASE_URL = HTTPS домен сервиса. REDIS_URL должен ссылаться на Redis.
4. Оставить PAYMENTS_ENABLED=false, IMAGE_GENERATION_ENABLED=false. Проверить /health. Не переключать webhook до тестирования.
5. Настроить CLOUDFLARE_ACCOUNT_ID и CLOUDFLARE_API_TOKEN, убедиться в наличии бесплатного лимита и проверить бюджет, затем включить IMAGE_GENERATION_ENABLED и проверить реальные изображения. Тесты Telegram сначала в тестовой среде; перед боевой оплатой подключить рабочую поддержку /paysupport, сверку ошибок и фронтенд, после чего отдельно включить PAYMENTS_ENABLED.
6. Для webhook использовать setWebhook с secret_token и allowed_updates ["message","pre_checkout_query"]. Не записывать токен в историю терминала или логи.

## API для фронтенда
POST /api/auth/session {"init_data":"..."} -> access_token, user, features. Остальные клиентские запросы используют Authorization: Bearer <access_token>. Сессия 1 час; при истечении нужно заново открыть Mini App. initData однократно погашается.
GET /api/me (включая доступность бюджета), GET /api/assets, GET /api/assets/{asset_id}/image (загрузить fetch с Authorization, затем blob URL).
POST /api/assets/{asset_id}/send — отправляет разрешённую версию WEBP только в личный чат владельца с ботом, без платной рассылки; лимит 3/мин и 20/сутки на пользователя, 60/ч в staging. Telegram должен разрешать сообщение от бота.
POST /api/studio/generate {"preset_code":"cyber_cat","prompt":"..."} -> asset; 1 бесплатная генерация в день UTC. При ошибке генератора квота возвращается (аварийное завершение процесса требует восстановления).
POST /api/assets/{asset_id}/unlock — тратит 1 HD-кредит.
POST /api/billing/create-invoice {"product_code":"remove_watermark_35","asset_id":"<UUID>"} -> invoice_url, order_id. Пакеты HD без asset_id. Открыть инвойс через Telegram.WebApp.openInvoice; результат сверять GET /api/orders/{order_id}, затем /api/me и /api/assets. Только статус paid от сервера даёт право на товар.
POST /api/tg/webhook — Telegram, проверяет секрет.
POST /api/support/ask {"question":"...","escalate":false}.
POST /api/studio/rewarded-start, POST /api/ads/s2s-callback, POST /api/studio/rewarded-unlock.

## Docker / VPS
Скопировать .env.example в .env. Указать DB_ADMIN_PASSWORD, ADMIN_DATABASE_URL с aura_admin и DATABASE_URL с aura_app (разные случайные пароли), хост db; REDIS_URL=redis://redis:6379/0. Запустить docker compose up -d --build. Сервис migrate выполняется однократно, затем api. Не публиковать секреты. В production используйте отдельный migration job.

## Проверки
`python -m pytest -q` выполняет unit-тесты. Интеграционный тест требует чистые PostgreSQL/Redis и AURA_INTEGRATION=1 после `python -m app.migrate`. В тесте Bot API и генератор замокированы — реальных денег не списывает.

### v2.7 — community beta (staging)
- Free guild creation, code-based membership (one guild/user, 50 members/guild, 1000 guilds total). Members may leave; owners cannot transfer/disband yet.
- UTC daily raids: one contribution/user/day across guilds; three participants complete the raid. XP is cosmetic, not convertible to Stars.
- Two original pre-rendered collectible sticker drops, 100 editions each. Genesis Crystal is free; Raid Guardian requires participation in a completed raid. Edition ownership and stock are persisted and atomically allocated. Preview artwork is visible to authenticated users; claimed stickers can be sent to the user's own bot chat.
- No paid AI calls, paid broadcasts, extra services or Stars purchases for community features. No change to image generation limits. Existing preview PNGs are migrated to the small corner watermark using stored originals.
- Production, payments, paid guild boosts, real subscriptions, sponsorships and B2B remain out of scope for this beta.
