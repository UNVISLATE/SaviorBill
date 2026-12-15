# SaviorBill: инструкции для агентов

Этот файл — единый набор правил для всех coding-агентов (Claude Code, OpenCode,
Codex и др.). `CLAUDE.md` оставлен как совместимый импорт этого файла. Правила
применяются вместе с документацией конкретной подсистемы. Архитектурные
решения ищутся в `docs/`, README рядом с подсистемой и в актуальных
design-документах, если они есть.

## 1. Архитектурная модель (обязательно к соблюдению)

Подробнее: [`docs/architecture.md`](docs/architecture.md).

- **billing** (`src/`) — один процесс в контейнере: FastAPI HTTP/WS API + ядро
  + встроенные фоновые циклы из `src/lifespan.py`. Масштабируется
  горизонтально одинаковыми копиями на одном или нескольких серверах.
- **LuaWorker** (`luaworker/`) и **MediaWorker** (`mediaworker/`) — такие же
  самостоятельные одинаковые процессы, масштабируются копиями.
- **scheduler** (`scheduler/`, Go) — отдельный сервис Active-Passive (PostgreSQL
  advisory lock). Его роль: таймер/dispatcher transactional outbox
  `scheduled_tasks`, публикация due-задач в Valkey Stream, восстановление
  просроченных lease, публикация cron-событий. Scheduler не исполняет
  бизнес-логику, не проксирует API-чтения в БД и не является общим фоновым
  воркером.
- **Общее состояние** — только PostgreSQL (источник истины) и Valkey (очереди,
  стримы, consumer groups, lease/locks, shared-кэши, heartbeat). Локальные
  очереди, локи и бизнес-кэши запрещены: они ломают multi-instance.
- **Запрещено без явного архитектурного решения**:
  - выделять отдельный процесс/сервис `billing-consumer`, API-core worker и
    т.п.;
  - запускать несколько процессов внутри одного контейнера (например
    `UVICORN_WORKERS>1`) вместо масштабирования копиями;
  - переносить outbox-запись, исполнение задач или бизнес-retry/DLQ из billing
    в scheduler;
  - подгонять метрики/тесты костылями (скрытые воркеры, обход проверок,
    подмена polling/окон замера, увеличение пула вместо устранения лишних
    запросов).
- `clientui`/`adminui` — отдельные контейнеры со статикой; статику в Caddy не
  переносить, BFF `catalogs + services` не делать.
- Для realtime-статусов использовать WebSocket/SSE и чтение состояния из
  Valkey, когда это соответствует контракту подсистемы; polling/rest остаётся
  fallback/источником истины, если состояние ещё не попало в БД — протокол
  должен быть client-driven.

### Контракт фоновых задач

- Задачи создаются/изменяются/отменяются в `scheduled_tasks` из billing в
  **той же транзакции**, что и бизнес-изменение (`src/services/scheduler_outbox.py`).
- scheduler: `pending -> dispatched` + `XADD billing:tasks:ready` (HMAC
  `BUS_SIGNING_KEY`); backpressure по consumer group `billingexecutors`;
  `ReconcileStale` для `dispatched`/`processing` с истёкшим lease; cron-события
  (`cron_media_cleanup`, `cron_media_sweep`).
- `BillingTaskConsumer` (внутри billing, `src/services/billing_consumer.py`):
  consumer group `BILLING_READY_GROUP`, имя consumer = `instance_id`,
  `FOR UPDATE SKIP LOCKED`, проверка `status`/`version`, lease `locked_until` +
  heartbeat для долгих split-задач, исполнение через `BillingExecutor`
  (`src/services/billing_executor.py`).
- `XACK` — только после успешной фиксации результата. Если не удалось
  сохранить failure-состояние, `XACK` не делать (сообщение остаётся в PEL и
  будет восстановлено). Не оставлять silent `done` при ошибках.
- Бизнес-retry/backoff/`dead`/DLQ — в consumer; восстановление после
  падения/истечения lease — в scheduler. `scheduled_tasks` статусы:
  `pending`, `dispatched`, `processing`, `done`, `dead`, `cancelled`.

## 2. Структура

- Billing-код — `src/`.
- Billing-интеграции с Lua — `src/lua/`.
- Go scheduler — `scheduler/`.
- LuaWorker runtime — `luaworker/src/`.
- MediaWorker — `mediaworker/src/`.
- Admin UI — `adminui/src/`.
- Миграции — `migrations/`; релизные ревизии не переписывать, изменения схемы
  оформлять новой миграцией.
- Lua-скрипты интеграций хранятся отдельно от runtime-кода: рабочие —
  `data/lua/`, примеры — `examples/lua/`, тестовые — `tests/data/lua/`.
- Актуальный контракт Lua и инструкция для ИИ — `docs/lua/scripts.md` и
  `docs/lua/llms.txt`.
- WS-роуты billing — `src/apiws/v1/`, регистрация в `src/apiws/v1/__init__.py`;
  общую авторизацию брать из `src/apiws/authctx.py`, если handshake не требует
  отдельного протокола.
- Ключевые контракты и потоки — `docs/architecture.md`, `docs/services.md`,
  `docs/payments.md`, `docs/security.md`, `docs/telemetry.md`,
  `docs/reference/statuses-and-actions.md`.

## 3. Общие правила работы

- Делать точечные изменения в рамках задачи. Несвязанный код не менять.
- Не оставлять мёртвый код, закомментированные обходы и временные заглушки.
- Если временный workaround неизбежен — явно описать причину и дальнейший план.
- Перед добавлением helper/логики искать существующий аналог и переиспользовать
  его.
- Не добавлять зависимости и инструменты без необходимости.
- Не добавлять комментарии, которые повторяют код. Комментарий должен объяснять
  только неочевидную причину или ограничение.
- Не скрывать ошибки широкими `except` и silent fallback. Ошибки должны быть
  обработаны по существующему контракту или переданы выше.
- При изменении контракта (API, Lua, события, схемы, формат задач, env)
  одновременно обновлять код, документацию, примеры и тесты.
- При изменении Lua-контракта обновлять `docs/lua/scripts.md`,
  `docs/lua/llms.txt`, примеры, тестовые Lua-скрипты и связанные схемы/тесты,
  сверяясь с `src/lua/`, `luaworker/src/handlers.lua` и runtime-схемами.
- Анализировать зону поражения (blast radius): связанные схемы, эндпоинты,
  DTO заказов/платежей, контекст Lua, фоновые задачи, concurrency/multi-instance
  и тесты.
- Не коммитить секреты, runtime-данные, логи, временные файлы и локальные
  заметки. `docs/local/` в `.gitignore`; `clientui/data-private/` не добавлять.

## 4. Безопасность и архитектурные инварианты

- Секреты, токены и подписи сравнивать constant-time (`hmac.compare_digest` и
  аналоги).
- Пароли хэшировать строго Argon2id (`src/security/sec/crypt.py`,
  `src/security/sec/pwd.py`). Preset по умолчанию `medium` не ослаблять;
  `ARGON2_CONCURRENCY` задаётся отдельно (без auto-пресета, ослабляющего
  хэширование).
- Секреты в БД шифруются через `SecBox` (`src/security/sec/box.py`);
  `SECRETS_KEY` не логировать и не коммитить.
- JWT — RS256 key ring (`src/security/sec/jwt.py`); `ALLOWED_ALGS` не
  расширять, `kid` проверять по key ring.
- Пользовательский текст выводить через безопасные React bindings; не применять
  `dangerouslySetInnerHTML` без санитизации.
- Использовать параметризованные SQL-запросы и безопасные API запуска процессов.
- Загружаемые файлы проверять на сервере по типу, размеру и содержимому; одной
  клиентской валидации недостаточно.
- Проверять токен и права до начала полезной работы HTTP/WS-обработчика.
- **Ценообразование и заказы (Zero Trust to Client):** авторитарный расчёт
  стоимости, срока и настроек (`services.pricing.resolve_service_order`)
  выполняется строго на сервере. Для `target=service` прямое поле `amount`
  запрещено схемой `PaymentCreate` (422/ValidationError); клиент передаёт
  параметры заказа (`custom_amount`, `tier_code`, `components`, `form`),
  валидируемые по схеме ценообразования услуги (`fixed`, `custom`, `tiered`,
  `configurable`).
- **Покупка с баланса:** контракт `201 Created`, `Location`, `pending`,
  `Idempotency-Key`, outbox `svc_deliver` в той же транзакции. `ORDER_CREATED`
  публикуется после accepted (best-effort); `SERVICE_DELIVERED` — только после
  перехода заказа в `active`.
- **Финансовая целостность:** любые списания/начисления баланса и бонусов
  выполнять под пессимистичной блокировкой `lock_account FOR UPDATE`; выдачу
  ключей из пулов — через `SKIP LOCKED`.
- **Изоляция данных плагинов:** таблицы сторонних расширений создавать строго в
  изолированных схемах `plugin_{slug}` с учётом в `public.plugin_migrations`.
  Сущности ядра расширять через поля `custom_public` и `custom_private`
  (`JSONB`). Схему `public` мусорными таблицами не засорять.
- **Защита Cloud-роутов:** эндпоинты `/api/v1/cloud/*` доступны строго роли
  `owner` (`acc.role.key == "owner"`).
- **Valkey Streams:** на task-стримах не использовать приблизительный `MAXLEN`,
  который может срезать unacked сообщения. Retention — через
  `StreamRetention`/`XTRIM MINID` по ack-aware границе. Для `task_archive`
  новые записи всегда получают `event_id` (`ON CONFLICT DO NOTHING`).
- **Настройки:** `SystemSettingsMngr` использует L1+Valkey и negative-cache
  `settings:miss:*`; при записи/инвалидации чистить оба уровня. Новые локальные
  кэши бизнес-данных не добавлять.
- **HTTP/WS ошибки:** pool timeout (`sqlalchemy.exc.TimeoutError`) должен
  отдаваться по контракту `503 + Retry-After` с rate-limited логом/метрикой,
  не превращаться в шторм 500/traceback.
- **Нагрузка и замеры:** не подгонять harness/окна/polling под красивую метрику;
  сначала корректность контракта и честная методика замера. Stress-стенд живёт
  отдельно (`shopstress`) и не является частью runtime-кода.

## 5. Команды проверки

Команды выполняются из корня репозитория в PowerShell.

### Billing unit-тесты

```powershell
$env:PYTHONPATH = "src"
pytest -c deploy/test/pytest.ini --rootdir=. -m unit
```

### Mediaworker unit-тесты

```powershell
Push-Location mediaworker
$env:PYTHONPATH = "src"
pytest -q
Pop-Location
```

### Scheduler-тесты (Go)

```powershell
Push-Location scheduler
go test ./...
Pop-Location
```

### Полный integration-прогон

```powershell
docker compose -f deploy/dev/docker-compose.yml -f deploy/test/docker-compose.yml up --build --abort-on-container-exit --exit-code-from tests
```

После прогона тестовый стек останавливается отдельно:

```powershell
docker compose -f deploy/dev/docker-compose.yml -f deploy/test/docker-compose.yml down -v
```

### Admin UI

```powershell
Push-Location adminui
npm run typecheck
npm run lint
npm run build
Pop-Location
```

### LuaWorker

Dockerfile LuaWorker запускает встроенные Lua-тесты на стадии сборки:

```powershell
docker build -f luaworker/Dockerfile -t saviorbill-luaworker luaworker
```

### Makefile

Если доступен GNU Make, эквивалентные цели:

```text
make unit
make mw-unit
make test
```

## 6. Когда какую проверку запускать

- Изменения только в billing unit-логике: billing unit-тесты.
- Изменения в `mediaworker/`: mediaworker unit-тесты.
- Изменения в `scheduler/`: `go test ./...`.
- Изменения в `luaworker/`: сборка LuaWorker.
- Изменения API, БД, Valkey, worker-контрактов или межсервисных сообщений:
  полный integration-прогон.
- Изменения в `adminui/`: typecheck, lint и build.
- Изменения в моделях/миграциях/бэкенде: пересобрать и перезапустить
  dev-контейнеры (`docker compose -f deploy/dev/docker-compose.yml up -d --build <service>`),
  проверить статус контейнеров, логи ошибок и накат миграций в БД напрямую.
- Для существенных UI, WS и runtime-изменений выполнить живую проверку на
  dev-стеке. Если доступен Playwright MCP — проверять реальные сценарии ввода,
  отсутствие потери фокуса, визуальное выравнивание блоков, доступность и
  читаемость; не устанавливать Playwright только ради инструкции.
- Полную пересборку без кэша выполнять для крупных изменений или перед
  релизом:

```powershell
docker compose -f deploy/dev/docker-compose.yml build --no-cache
```

Не требуется запускать весь набор проверок после каждой мелкой правки, если
затронутая подсистема и риск изменения очевидны.

## 7. Frontend conventions & sbuiSDK

- **Тема и палитра:** тёмная тема (Stealth Canvas `#09090b`, поверхности
  `#141417` и `#1e1e24`). Основные акценты: `#009080`, `#0C5E53`, `#00c7b0`
  (дефолтный синий Tailwind `#3b82f6` запрещён).
- **Библиотека sbuiSDK (`vendor/sbuiSDK`):**
  - опенсорс-подлицензия Apache-2.0, подключена как Git-субмодуль
    (`vendor/sbuiSDK`);
  - в `adminui/package.json` подключена локально:
    `"@unvislate/sbui-sdk": "file:../vendor/sbuiSDK"`;
  - в `adminui/vite.config.ts` и `adminui/tsconfig.app.json` настроен алиас на
    `../vendor/sbuiSDK/src` для мгновенного HMR без предварительной компиляции;
  - **офлайн-сборка:** `adminui` обязан собираться полностью автономно без
    доступа к внешним npm-реестрам.
- **Инварианты Liquid QR (`QRCode`):**
  - QR-код обязан быть 100% сканируемым камерами мобильных телефонов и
    приложений (Google Lens, iOS Camera, Hiddify, v2rayNG, Sing-box);
  - уровень коррекции ошибок — строго **Level H** (30% избыточность);
  - угловые финдеры: сохранять оптическое соотношение **1:1:3:1:1** через
    вложенные скруглённые прямоугольники (7×7 модулей внешняя рамка, 5×5
    белый зазор, 3×3 зрачок). Не использовать SVG-обводки (`stroke`), выходящие
    за границы 7×7;
  - отступ (Quiet Zone): не менее 4 модулей;
  - центральный вырез: круглая плашка диаметром не более 22% от размера кода с
    векторным логотипом UNVI (`UNVIDark.svg`);
  - запрещены сторонние бренды, имена и самолёты Telegram в компонентах и пропах.
- **Диалоговая архитектура (Dialog-First):** витрина и чекаут оформляются как
  сфокусированные центрированные модальные диалоги.
- **Инвариант доставки цифровых ключей (`KeyPool`):**
  - ключи не имеют декларативных UI-манифестов; доставка ключа — нативный
    процесс (маскирование, копирование, скачивание `.txt`);
  - инструкции по активации — форматированные Markdown-файлы (`.md`),
    открывающиеся в отдельном вторичном модальном окне с поддержкой
    изображений и шагов.
- Для скрытия блока без сохранения пустого места использовать
  `max-h-0 overflow-hidden` с переходом к нужному `max-h-*`, а не только
  `opacity-0`.
- Кастомные модалки и lightbox, которым не подходит стандартный Dialog,
  рендерить через `createPortal` в `document.body`.
- Логотипы студии и проекта оставлять квадратными; круглую обрезку использовать
  только для пользовательских аватаров.

## 8. Читаемость кода и объяснений

- Код должен читаться человеком: явные имена, явные потоки данных и побочных
  эффектов, минимум «магии» и неявных связей между модулями.
- Четко разделять ответственность: HTTP-слой, доменная логика, доступ к БД,
  фоновые задачи и интеграции не должны смешиваться в одном месте без причины.
- Комментарии — только по делу: краткое описание назначения функции/класса,
  контракта, неочевидной причины или ограничения. Не комментировать каждую
  строку и не пересказывать код.
- В начале файлов не оставлять длинные «полотна» об истории/общих
  рассуждениях/дублировании документации. Достаточно короткого docstring или
  заголовка о назначении файла; остальное — в `docs/` или в docstring функции.
- Мусорные комментарии, устаревшие пояснения, закомментированный код и
  «исторические» заметки в коде убирать.
- Объяснения изменений и архитектуры давать на уровне пользовательского/
  системного потока, а не списком внутренних сущностей. Пример правильного
  уровня: «`POST /api/v1/...` создаёт заказ и ключ идемпотентности → заказ и
  задача outbox сохраняются в PostgreSQL в одной транзакции → scheduler
  публикует задачу в Valkey Stream → один из billing-инстансов забирает
  сообщение, выполняет доставку и фиксирует результат». Нельзя ограничиваться
  фразой вида «убран сервис X и параметр Y=false» без объяснения, что это
  такое, зачем было нужно и что происходит в потоке теперь. Если упоминается
  внутреннее имя/флаг/сервис — кратко объяснить его роль в цепочке.

## 9. Git

- Коммиты группировать по логическим изменениям.
- Сообщения оформлять в стиле Conventional Commits:
  `feat(scope): ...`, `fix(scope): ...`, `refactor(scope): ...`,
  `perf(scope): ...`, `docs(scope): ...`.
- Не коммитить секреты, runtime-данные, логи, временные файлы и локальные
  заметки.
- Перед коммитом проверить `git status --short` и `git diff --stat`.
- Рабочее дерево перед началом аудита/крупной задачи должно быть чистым.
