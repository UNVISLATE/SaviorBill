# Архитектура SaviorBill

Документ фиксирует текущую архитектурную модель, границы сервисов и контракт
фоновой обработки задач. Если код расходится с этим документом, сначала нужно
сверить runtime/схемы, затем исправить код и документ в одной задаче.

## 1. Процессы и сервисы

| Компонент | Модель | Назначение |
|---|---|---|
| **billing** (`src/`) | один процесс в контейнере; масштабируется одинаковыми копиями | FastAPI HTTP/WS API, ядро (модели, `BillingExecutor`), встроенные фоновые циклы из `src/lifespan.py` |
| **LuaWorker** (`luaworker/`) | одинаковые процессы; масштабируется копиями | исполнение Lua-скриптов из `lua:tasks`, ответы в персональный `lua:resp:{cid}` |
| **MediaWorker** (`mediaworker/`) | одинаковые процессы; масштабируется копиями | обработка медиа из `media:tasks`, результаты в `media:results` / `media:job_events` |
| **scheduler** (`scheduler/`) | Active-Passive (PostgreSQL advisory lock) | таймер и диспетчер transactional outbox `scheduled_tasks`, восстановление просроченных lease, публикация cron-событий |
| **PostgreSQL** | общее состояние | источник истины: заказы, платежи, `scheduled_tasks`, настройки, архивы |
| **Valkey** | общее состояние | очереди/стримы, consumer groups, lease/locks, shared-кэши, pub/sub и heartbeat |

Ключевое ограничение: **billing не дробится на отдельные роли** (API-only,
core-worker, `billing-consumer` и т.п.). Встроенные фоновые циклы — часть
процесса billing; несколько инстансов запускаются как одинаковые копии на одном
или нескольких серверах и координируются через PostgreSQL/Valkey.

Нельзя запускать несколько процессов внутри одного контейнера (например,
`UVICORN_WORKERS>1`) как способ «ускорить» billing: масштабирование делается
копиями инстансов, пулы БД считаются от числа копий.

`clientui`/`adminui` — отдельные контейнеры со статикой; в Caddy статику
billing не переносить, BFF `catalogs + services` не делать.

## 2. Контракт фоновых задач (transactional outbox)

```text
billing API/ядро
  └─ в одной транзакции с бизнес-изменением:
       user_services / user_payments / ...
       INSERT/UPDATE/CANCEL scheduled_tasks (src/services/scheduler_outbox.py)
                 │
                 ▼
scheduler (active leader)
  ├─ LISTEN sb_sched_events + периодический sweep (горизонт)
  ├─ DispatchBatch: pending -> dispatched + locked_until
  └─ XADD billing:tasks:ready (HMAC BUS_SIGNING_KEY)
                 │
                 ▼
billing (BillingTaskConsumer внутри lifespan.py, consumer group billingexecutors)
  ├─ XREADGROUP / XAUTOCLAIM (имя consumer = instance_id)
  ├─ claim строки scheduled_tasks: FOR UPDATE SKIP LOCKED, проверка status/version
  ├─ processing + lease locked_until (+ heartbeat для долгих split-задач)
  ├─ BillingExecutor: доставка, истечение, продление, recheck, media cleanup и т.д.
  ├─ фиксация результата в БД (done / pending+backoff / dead+DLQ)
  └─ XACK только после успешной фиксации (если failure не сохранён — не ACK)
```

Статусы `scheduled_tasks`: `pending`, `dispatched`, `processing`, `done`,
`dead`, `cancelled`. Активные `dedup_key` уникальны (partial unique index).

### Границы ответственности

- **Создание/изменение/отмена задач в `scheduled_tasks`** — billing, строго в
  той же транзакции, что и бизнес-изменение. Передавать это в scheduler по
  HTTP нельзя: потеряется атомарность заказа/платежа и outbox.
- **scheduler**:
  - поиск due-задач (`LISTEN/NOTIFY`, in-memory min-heap, горизонт);
  - `pending -> dispatched` и публикация в `billing:tasks:ready`;
  - backpressure по consumer group `billingexecutors` (`lag + pending`);
  - восстановление `dispatched`/`processing` с истёкшим lease (`pending` с
    backoff или `dead` + DLQ);
  - публикация cron-событий (`cron_media_cleanup`, `cron_media_sweep`).
- **BillingTaskConsumer (внутри billing)**:
  - выполнение задач через `BillingExecutor`;
  - бизнес-retry/backoff/`dead`/DLQ при ошибке исполнения; ошибка сохранения
    failure-состояния не должна приводить к `XACK`;
  - heartbeat lease для долгих задач.
- **Не отдавать scheduler'у**: исполнение бизнес-логики, проксирование
  API-чтений в БД, запись outbox из API, бизнес-retry/DLQ-решения,
  `TaskLogArchiver`, `MediaResults`, `MediaJobEvents`.
- **Потенциальные кандидаты на scheduler в будущем** (только после отдельного
  решения): кластерные агрегаты по задачам/заказам для метрик (сейчас
  `RuntimeMetricsCollector` в каждом billing-инстансе делает одинаковые
  запросы в БД) и, опционально, Valkey-only `StreamRetention` (сейчас в
  billing под Valkey-локом). Это не часть текущего контракта.

## LuaWorker
- **lua:results удалён.** Результат кладётся только в персональный список
  `lua:resp:{cid}` (RPUSH + EXPIRE), billing читает его через BLPOP. Задачи и
  ответы подписаны HMAC (`BUS_SIGNING_KEY`), в задаче передаются `resp_key`,
  `deadline_ms` и `memory_warn_mb`. Общий стрим результатов и его MAXLEN больше
  не используются; `StreamRetention` его не обслуживает.
- **Логи и диагностика.** `run_script` возвращает `logs` и при успехе, и при
  ошибке/таймауте; `main.lua` пишет `lua:log:{cid}` с TTL `LUA_LOG_TTL`, а
  billing сохраняет логи в `task_archive.logs` и (для операций) `lua_cid` в
  `result_payload`. Диагностический дамп формата A (стек/traceback, пик памяти,
  инструкции, время, логи, безопасный ctx, ошибка) сохраняется в
  `PRIVATE_DATA_DIR/lua_diagnostics` + таблицу `lua_diagnostics` при превышении
  `lua.memory_warn_mb` (дефолт 64 МБ) или ошибке скрипта; retention —
  `lua.diagnostics_retention_days` (дефолт 7 дней, фоновая очистка в billing).
- **Таймаут.** Дедлайн задачи проверяется до старта, в debug-хуке (wall-clock),
  в HTTP-запросах (timeout ограничивается остатком дедлайна) и в cache-операциях;
  по истечении задача прерывается, lock снимается, XACK выполняется, ошибка
  возвращается в `resp_key`. Лимит инструкций и лимит памяти — мягкие,
  настраиваемые (`LUA_MAX_INSTRUCTIONS`, `LUA_MEMORY_WARN_MB`).
- **State и соединения.** Скомпилированный чанк кэшируется по sha256 кода, но
  каждый запуск получает новый sandbox с подменённым `_ENV` (изоляция
  глобальных/локальных состояний). Cache-соединение Valkey ограничено таймаутом
  и закрывается после выполнения (включая путь ошибки).

## 3. Встроенные фоновые циклы billing

Стартуют и останавливаются в `src/lifespan.py`; это один процесс billing:

| Цикл | Файл | Назначение |
|---|---|---|
| `BillingTaskConsumer` | `src/services/billing_consumer.py` | чтение `billing:tasks:ready`, claim/lease, запуск `BillingExecutor` |
| `TaskLogArchiver` | `src/services/task_log_archive.py` | `tasklog:archive` → PostgreSQL `task_archive` (consumer group) |
| `StreamRetention` | `src/services/stream_retention.py` | `XTRIM MINID` по ack-aware границе, под Valkey-локом |
| `RuntimeMetricsCollector` | `src/telemetry/runtime_metrics.py` | gauges пула, очередей, стримов, Argon2 |
| `MediaResults` | `src/services/media_results.py` | `media:results` → `system_media` / `scheduled_tasks` |
| `MediaJobEvents` | `src/services/media_job_events.py` | `media:job_events` → `worker_jobs`; локальный sweep по умолчанию выключен, cron идёт через scheduler |
| `LuaMetricsCollector` | `src/telemetry/instance_metrics.py` | `SCAN lua:metrics:*` → Prometheus gauges |
| `SelfMetricsPusher` | `src/telemetry/instance_metrics.py` | heartbeat CPU/RSS инстанса в Valkey |
| `StatsBroadcaster` | `src/services/stats_broadcaster.py` | системная статистика для WS из Valkey |
| `LuaDiagnosticsCleaner` | `src/services/lua_diagnostics.py` | retention файлов/записей `lua_diagnostics` по `lua.diagnostics_retention_days` |

## 4. Общее состояние и multi-instance правила

- Очереди, стримы, consumer groups, lease/locks, shared-кэши и межсервисные
  события — только PostgreSQL/Valkey. Локальные очереди/локи/бизнес-кэши
  запрещены: они ломают multi-instance и failover.
- В `SystemSettingsMngr` есть существующий L1-кэш настроек в процессе + Valkey;
  запись/инвалидация должны синхронно чистить оба уровня. Новые локальные
  кэши без явного архитектурного решения не добавлять.
- Подготовленные immutable-объекты ключей (например RSA-ключи JWT) могут
  кэшироваться в процессе как производные от конфигурации, но не должны быть
  источником бизнес-истины.
- Все инстансы одного сервиса используют один образ/код; различаться может
  `instance_id`/имя consumer'а. Задачи и сообщения распределяются через
  consumer groups и `SKIP LOCKED`/lease/version.
- Сумма подключений к PostgreSQL:
  `N_billing × (DB_POOL_SIZE + DB_MAX_OVERFLOW) + scheduler(4) + mediaworker + запас < max_connections`.
  Увеличение пула не является заменой устранению лишних запросов и удержания
  сессий.
- Scheduler — осознанно Active-Passive singleton: один leader работает с БД,
  остальные standby для HA. Его нагрузка на БД ограничена `LISTEN/NOTIFY`,
  периодическим sweep и dispatch-батчами.

## 5. Ключевые контракты

- **Покупка с баланса** (`src/api/v1/user/services.py::create_service`):
  `201 Created`, `Location`, заказ `pending`, `Idempotency-Key`, списание под
  `lock_account`, outbox `svc_deliver` в той же транзакции; событие
  `ORDER_CREATED` — после accepted (best-effort), `SERVICE_DELIVERED` — только
  после `active`.
- **Ценообразование (Zero Trust to Client)**:
  `src/services/pricing.py::resolve_service_order`; для `target=service` поле
  `amount` в `PaymentCreate` запрещено (422), параметры заказа валидируются по
  типу цены (`fixed`, `custom`, `tiered`, `configurable`).
- **Оплата**: `src/dependencies/payment.py`, `docs/payments.md`,
  статусы/переходы в `docs/reference/statuses-and-actions.md`.
- **Услуги/цены/манифесты**: `docs/services.md`, `docs/reference/statuses-and-actions.md`.
- **Lua-контракт**: `docs/lua/scripts.md`, `docs/lua/llms.txt`, runtime
  `luaworker/src/`, интеграции `src/lua/`; менять и документировать синхронно.
- **Секреты, подписи, SSRF, auth**: `docs/security.md`; `SecBox` в
  `src/security/sec/box.py`; JWT RS256 key ring в `src/security/sec/jwt.py`;
  Argon2id в `src/security/sec/pwd.py` (default `medium`, `ARGON2_CONCURRENCY`
  отдельно).
- **Стримы и retention**: `docs/telemetry.md`; на task-стримах нельзя
  использовать приблизительный `MAXLEN`; `StreamRetention` режет только
  подтверждённую часть; `task_archive.event_id` генерируется для новых записей.
- **Realtime**: SSE account events `src/api/v1/user/events.py` +
  `src/services/account_events.py` (hint в Valkey, REST/polling — источник
  истины); WS billing — `src/apiws/v1/`, авторизация `src/apiws/authctx.py`.
- **Настройки**: `src/models/system_settings.py` — L1/Valkey, negative-cache
  `settings:miss:*`, инвалидация при `set()`/`invalidate()`.
