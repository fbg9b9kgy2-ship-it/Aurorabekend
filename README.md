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

## v2.8.1 staging — ручная студия, Creator Market, конкурс
- `POST /api/studio/drawing?title=...`: авторизованный PNG 512×512, без водяного знака для оригинальных рисунков, без AI/Stars. Канонизация PNG, дедупликация пикселей, 5 новых в сутки и 20 на аккаунт, общий лимит 30/24ч и 25 MiB для ручных рисунков в рамках 150 MiB хранилища. Приватное чтение/отправка через штатную галерею.
- `POST /api/creator/draft`: теперь постоянная заявка, не временный Redis-черновик; 3 в сутки, максимум 500 в тесте. Проверяются права (декларация), размер, пустые и одноцветные изображения, точные дубликаты; похожие изображения помечаются модератору. Это не автоматическая проверка авторских прав или запрещённого контента.
- `GET /api/moderation` и `POST /api/moderation/{id}/review`: только для числовых Telegram ID из `MARKET_MODERATOR_IDS` (по умолчанию пусто), нельзя одобрить свою работу. Отклонение требует причины; одобренную работу можно снять с витрины. Старый черновик можно перенести вручную из кабинета.
- `GET /api/market?q=...&category=...`: поиск по названию, фильтрация, водяные превью; пока платежи выключены, это витрина одобренных работ. Отдельно есть поиск собственной галереи и импорт PNG/JPEG/WebP с устройства. Внешний поиск картинок не подключён.
- Только при двух явно включённых флагах `PAYMENTS_ENABLED` **и** `MARKET_PAYMENTS_ENABLED` (по умолчанию false): 99 XTR/7 суток Creator Pass без автопродления, 10 новых публикаций за период; истечение не отзывает уже опубликованные товары. Цена одного стикера 49 XTR. Проверка checkout и webhook, покупка даёт право скачивания PNG; возврат отзывает право. Возврат пропуска снимает связанные публикации.
- Реестр автора: одна запись на подтверждённый заказ, в сотых долях XTR, 25% автору, 5% рефереру покупателя (при его отсутствии Aura), 60% Aura, 10% резерв. Без дублирования основной реферальной программы; после возврата запись становится refunded и исключается из суммы. 25 дней холда — внутренний учёт; вывод не подключён. Кабинет: суммы по всем операциям и последние 50 записей. Не включать реальные платежи до проверки webhook, условий лицензирования, выплат, поддержки и финансовой модели.
- `/api/contests`: недельный конкурс с одобренной работой, одна заявка и один голос на Telegram-аккаунт, голос за себя запрещён. Лидеры по голосам, без денежных призов, взносов или Stars. Это не защита от мультиаккаунтов.
- `/api/games/quiz`: ежедневная викторина (UTC), ответ сверяется сервером, один ответ в сутки, счёт правильных ответов хранится в БД. Никаких платных API.
- Проверки: `AURA_INTEGRATION=1 python -m pytest -q` с отдельными PostgreSQL/Redis; тестовые платежи используют подмену Telegram API и синтетические webhook. Настоящие Stars не списываются.

## v2.9 staging — администрирование, жалобы, редактор и карточка покупки
- `AURA_ADMIN_IDS`: отдельный серверный список Telegram ID с повышенными правами (не равнозначен MARKET_MODERATOR_IDS). Профиль возвращает is_admin только для авторизованного пользователя из списка. Администратор не может заблокировать себя или другого администратора.
- `POST /api/reports`, `GET /api/reports`: жалобы на одобренные работы, нарушения, другие вопросы и обжалования. Приватная история и решение. До 3 жалоб/24ч на аккаунт, 100/24ч общих, 5000 записей в staging. Запрещены повторные открытые жалобы на ту же работу или повторная открытая апелляция.
- `GET /api/admin/reports`, `POST /api/admin/reports/{id}/decision`: очередь с фильтром статуса, пагинацией, просмотром работы и обязательным решением при закрытии. `GET /api/admin/users`: поиск по Telegram ID/username; `POST /api/admin/users/{id}/restriction`: частичный, полный бан или снятие, 24ч/7д/30д/бессрочно, обязательная причина; `GET /api/admin/users/{id}/audit`: история санкций. Решения хранятся в PostgreSQL.
- Частичный бан блокирует новые публикации, участие в играх/рейдах, покупки, отправку стикеров, оставляет личную студию и чтение. Полный блокирует доступ к функциям студии и сообщества, сохраняет профиль, обжалование, поддержку, финансовый реестр и историю заказов. Проверка на каждом защищённом API-запросе, критические записи повторно проверяются внутри транзакции. Уже начатый внешний запрос может завершиться; возвраты и ранее подтверждённые оплаты обрабатываются. Бан независим от финансовой заморозки, не уничтожает рисунки/деньги. Витрина и конкурс скрывают работы ограниченного автора; после снятия вновь доступны, если остались одобренными. Ранее купленные работы сохраняют право скачивания для покупателя, если не сняты модерацией.
- 22 категории магазина, 27 AI-пресетов, поиск по стилю. Не добавляются сетевые вызовы или расход AI при рисовании. Редактор: кисть, ластик, линия, прямоугольник, эллипс, заливка, пипетка, размещаемый текст, цвет, непрозрачность, белый контур, отражение, поворот, локальный черновик, сохранение галереи.
- Цена стикера берётся из серверного каталога (49 XTR). В тестовом режиме карточка показывает цену и открывает предпросмотр заказа; кнопка оплаты отключена, счёт не создаётся. Самопокупки запрещены. PAYMENTS_ENABLED и MARKET_PAYMENTS_ENABLED остаются false по решению владельца.

## v2.9.1 staging — фото → AI-стикер
- Cloudflare Workers AI FLUX.2 Klein 4B: редактирование действительно использует исходное изображение (multipart `input_image_0`), пять режимов: улучшение, стикер, мультфильм, простой фон, произвольное описание. Модель может менять детали; прозрачный фон не гарантируется.
- `POST /api/studio/edit`: авторизация, явное согласие на отправку изображения Cloudflare, только base64 PNG холста 512×512, сервер декодирует и удаляет метаданные, отправляет единственное JPEG-превью 480×480. Источник не сохраняется на сервере; оригинальный холст и локальный черновик остаются на устройстве. Результат 512×512 с водяным знаком хранится приватно в галерее. Переключатель `IMAGE_EDIT_ENABLED` (не действует без прежнего `IMAGE_GENERATION_ENABLED` и настроенного Cloudflare).
- Общие для обеих AI-функций: дневная квота аккаунта, rate-limit, PostgreSQL-лимиты 5/24ч и 300 за весь тест, 150 MiB хранения; неудачные вызовы тоже учитываются в общем бюджете, личная квота возвращается при обработанной ошибке. Модель не делает дополнительные запросы, платные услуги и Stars не включаются.
- Предпросмотр до/после, отдельное сохранение результата, локальная коррекция света, контраста и Ч/Б с отменой. Для загрузки фото доступны PNG, JPEG и WebP.
