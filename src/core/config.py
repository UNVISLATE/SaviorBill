from __future__ import annotations

import ipaddress
import os
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from sqlalchemy.engine.url import URL

from utils.version import resolve_app_version

# Корень приложения: в Docker-образе — /app (VERSION лежит рядом), в
# локальном чек-ауте — корень репозитория (.git лежит рядом). Этот файл —
# src/core/config.py, поэтому корень — на два уровня выше src/.
_BASE_DIR = Path(__file__).resolve().parents[2]

APP_NAME = os.environ.get("APP_NAME", "SaviorBill")
APP_VERSION = resolve_app_version(_BASE_DIR)


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _root_domain(domain: str | None) -> str | None:
    """Корневой домен для сравнения DOMAIN/MEDIA_DOMAIN и вычисления cookie_domain.

    - IP-адреса (IPv4/IPv6, напр. 127.0.0.1) возвращаются как есть (не разбиваются по точкам).
    - localhost и любые его поддомены (*.localhost) возвращают 'localhost'.
    - Стандартные домены (admin.example.com) возвращают последние 2 части (example.com).
    """
    if not domain:
        return None
    host = domain.split(":", 1)[0].strip().lower()
    if not host:
        return None
    if _is_ip(host):
        return host
    if host == "localhost" or host.endswith(".localhost"):
        return "localhost"
    parts = host.split(".")
    if len(parts) < 2:
        return host or None
    return ".".join(parts[-2:])


class AppConfig(BaseSettings):
    """Конфигурация приложения (постоянные ENV (настройки) + разовые seed4settings)."""

    # Настройки

    # Приложение
    HOST: str = Field(default="0.0.0.0")
    PORT: int = Field(default=8000)
    RELEASE_CHANNEL: str = Field(default="latest")
    DEBUG: bool = Field(default=False)
    DOCS_ENABLED: bool = Field(default=True)

    # Публичные домены проекта
    DOMAIN: str | None = Field(default=None)
    MEDIA_DOMAIN: str | None = Field(default=None)

    # Публичный URL (редиректы OAuth, ссылки в письмах и т.п)
    PUBLIC_URL: str = Field(default="http://localhost:8000")
    MEDIA_PUBLIC_URL: str | None = Field(default=None)

    # URL сервиса mediaworker (внутренняя сеть) для служебных обращений billing.
    MEDIAWORKER_URL: str = Field(default="http://mediaworker:8001")

    # БД
    DB_DRIVER: str = Field(default="postgresql+asyncpg")
    DB_USER: str = Field(default="saviorbill")
    DB_PASS: str | None = Field(default=None)
    DB_PASS_FILE: str | None = Field(default=None)
    DB_HOST: str = Field(default="localhost")
    DB_PORT: int = Field(default=5432)
    DB_NAME: str = Field(default="saviorbill")
    DB_POOL_SIZE: int = Field(
        default=10, ge=1, le=200, description="Размер постоянного пула соединений SQLAlchemy"
    )
    DB_MAX_OVERFLOW: int = Field(
        default=10, ge=0, le=200, description="Запас дополнительных соединений при пиковой нагрузке"
    )
    DB_POOL_TIMEOUT: int = Field(
        default=10, ge=1, le=120, description="Таймаут ожидания свободного соединения из пула (сек)"
    )
    DB_POOL_RECYCLE: int = Field(
        default=1800, ge=-1, le=86400, description="Период обновления соединений для предотвращения обрывов (сек)"
    )

    # Argon2id. Preset выбирает memory/time/parallelism; concurrency ограничивает
    # число одновременных хешей в процессе и не входит в сам хеш.
    ARGON2_PRESET: str = Field(default="medium")
    ARGON2_CONCURRENCY: str = Field(default="auto")
    ARGON2_MEMORY_KIB: int | None = Field(default=None, ge=8_192, le=1_048_576)
    ARGON2_TIME_COST: int | None = Field(default=None, ge=1, le=10)
    ARGON2_PARALLELISM: int | None = Field(default=None, ge=1, le=8)

    # Valkey / Redis
    VALKEY_HOST: str = Field(default="localhost")
    VALKEY_PORT: int = Field(default=6379)
    VALKEY_DB: int = Field(default=0)

    # Auth / JWT
    # RS256 (асимметрия): billing подписывает access/refresh приватным ключом,
    # mediaworker проверяет access-токены только публичным (
    # — раньше был общий HS-secret, компрометация mediaworker позволяла
    # подделывать токены billing).
    JWT_PRIVATE_KEY: str | None = Field(default=None)
    JWT_PRIVATE_KEY_FILE: str | None = Field(default=None)
    JWT_PUBLIC_KEY: str | None = Field(default=None)
    JWT_PUBLIC_KEY_FILE: str | None = Field(default=None)
    # Идентификатор текущего ключа (JWT-заголовок ``kid``) — нужен для ротации
    # без мгновенного logout всех пользователей: новые
    # токены подписываются текущим ключом, но токены с предыдущим ``kid``,
    # выпущенные до ротации, ещё проверяются публичным ключом ниже, пока не
    # истечёт grace-период (обычно — REFRESH_TOKEN_TTL).
    JWT_KID: str | None = Field(default=None)
    JWT_KID_FILE: str | None = Field(default=None)
    # Предыдущий ключ (kid+публичный) — не секрет, хранится рядом с текущим
    # публичным ключом. Используется только для верификации, никогда для
    # подписи новых токенов. Отсутствует до первой ротации.
    JWT_PUBLIC_KEY_PREV: str | None = Field(default=None)
    JWT_PUBLIC_KEY_PREV_FILE: str | None = Field(default=None)
    JWT_KID_PREV: str | None = Field(default=None)
    JWT_KID_PREV_FILE: str | None = Field(default=None)
    JWT_ALG: str = Field(default="RS256")
    ACCESS_TOKEN_TTL: int = Field(default=15 * 60)
    REFRESH_TOKEN_TTL: int = Field(default=30 * 24 * 60 * 60)
    JWT_ISS: str = Field(default="saviorbill")

    # Папка приватного материала billing (приватный ключ JWT и т.п.) —
    # НЕ монтируется в другие сервисы (в отличие от DATA_DIR, общего с
    # mediaworker/luaworker). См. deploy/docker-compose.yml.
    PRIVATE_DATA_DIR: str = Field(default="data-private")

    # Шифрование секретов (SecBox / Fernet)
    SECRETS_KEY: str | None = Field(default=None)
    SECRETS_KEY_PATH: str | None = Field(default=None)
    AUTH_SESSION_HASH_KEY: str | None = Field(default=None)
    AUTH_SESSION_HASH_KEY_FILE: str | None = Field(default=None)

    # Бэкенд секретов (file|aws|gcp|azure|vault)
    SECRETS_BACKEND: str = Field(default="file")
    SECRETS_PREFIX: str = Field(default="saviorbill/")
    # Облачные координаты (нужны только для соответствующего бэкенда).
    SECRETS_AWS_REGION: str | None = Field(default=None)
    SECRETS_GCP_PROJECT: str | None = Field(default=None)
    SECRETS_AZURE_VAULT_URL: str | None = Field(default=None)
    SECRETS_VAULT_ADDR: str | None = Field(default=None)
    SECRETS_VAULT_TOKEN: str | None = Field(default=None)
    SECRETS_VAULT_AUTH: str = Field(default="token")
    SECRETS_VAULT_ROLE_ID: str | None = Field(default=None)
    SECRETS_VAULT_SECRET_ID: str | None = Field(default=None)
    SECRETS_VAULT_AUTH_MOUNT: str = Field(default="approle")
    SECRETS_VAULT_MOUNT: str = Field(default="secret")
    SECRETS_VAULT_TLS_VERIFY: bool = Field(default=True)
    SECRETS_VAULT_CA_FILE: str | None = Field(default=None)

    # Монтируемая папка данных (lua-скрипты, ключи, загрузки)
    DATA_DIR: str = Field(default="data")
    # Папка lua-скриптов. Если не задана явно - DATA_DIR/lua.
    LUA_SCRIPTS_DIR: str | None = Field(default=None)
    # Папка email-шаблонов (jinja2). Если не задана явно - DATA_DIR/email.
    EMAIL_TEMPLATES_DIR: str | None = Field(default=None)
    # Папка плагинов ядра. Если не задана явно - DATA_DIR/plugins.
    PLUGINS_DIR: str | None = Field(default=None)
    # Fail-closed миграции плагинов: TTL lock'а и максимум ожидания чужого lock'а.
    PLUGIN_MIGRATION_LOCK_TTL_SEC: int = Field(default=900, ge=60, le=86400)
    PLUGIN_MIGRATION_WAIT_SEC: int = Field(default=120, ge=30, le=3600)

    # LuaWorker (шина Redis Streams; ответы — персональный lua:resp:{cid})
    LUA_TASK_STREAM: str = Field(default="lua:tasks")
    LUA_GROUP: str = Field(default="luaworkers")
    LUA_CALL_TIMEOUT: int = Field(default=30)
    # Приблизительный потолок длины стрима lua:tasks (XADD ... MAXLEN ~ N);
    # consumer-group/PEL защищает непрочитанные задачи.
    LUA_TASK_STREAM_MAXLEN: int = Field(default=10_000)
    # Мягкий порог памяти Lua-скрипта (МБ): при превышении задача прерывается
    # и billing сохраняет диагностический дамп формата A.
    LUA_MEMORY_WARN_MB: int = Field(default=64, ge=1)
    # Срок хранения диагностических дампов Lua (дни): файлы + записи БД.
    LUA_DIAGNOSTICS_RETENTION_DAYS: int = Field(default=7, ge=1)
    # Метрики воркеров (lua:metrics:{consumer}, см. luaworker/src/main.lua) —
    # префикс ключей и период опроса billing-стороной для переэкспорта в
    # Prometheus (см. telemetry/lua_metrics.py).
    LUA_METRICS_PREFIX: str = Field(default="lua:metrics:")
    LUA_METRICS_POLL_INTERVAL_SEC: int = Field(default=15)
    LUA_METRICS_COLLECTOR_ENABLED: bool = Field(default=True)
    # Собственный heartbeat billing-процесса (см. §1: billing тоже виден в
    # списке инстансов наравне с media/lua) — push раз в *_INTERVAL_SEC в
    # billing:metrics:{consumer}, TTL — *_TTL_SEC (> интервала, иначе умерший
    # процесс выглядел бы живым дольше, чем на самом деле).
    SELF_METRICS_INTERVAL_SEC: int = Field(default=10)
    SELF_METRICS_TTL_SEC: int = Field(default=30)
    # WS /api/ws/v1/system/stats: период поллинга по умолчанию и допустимый
    # диапазон для клиентского override (см. api/v1/system/stats.py).
    SYSTEM_STATS_WS_DEFAULT_SEC: int = Field(default=5)
    SYSTEM_STATS_WS_MIN_SEC: int = Field(default=1)
    SYSTEM_STATS_WS_MAX_SEC: int = Field(default=60)
    # Сервисный токен LuaWorker - генерируемый секрет (файл LUA_SERVICE_TOKEN_FILE
    # по умолчанию либо облачный менеджер).
    LUA_SERVICE_TOKEN: str | None = Field(default=None)
    LUA_SERVICE_TOKEN_FILE: str | None = Field(default=None)
    # HMAC-ключ подписи сообщений lua:tasks/media:tasks/media:results
    # — общий с luaworker и mediaworker. Пустой = подпись
    # отключена (dev-режим); в проде (DEBUG=false) пустое значение — fail-fast
    # (bootstrap/safety.py), т.к. без подписи стрим не является trust-boundary.
    BUS_SIGNING_KEY: str = Field(default="")
    # Окно freshness для HMAC-подписи сообщений в очередях (streams): задача
    # может пролежать в backlog дольше 5 минут, поэтому ts сверяется с окном
    # ожидания очереди, а не с коротким RPC-таймаутом.
    BUS_SIGN_MAX_SKEW_SEC: int = Field(default=86_400, ge=300, le=604_800)

    # Billing executor & scheduler outbox stream
    BILLING_EXECUTOR_ENABLED: bool = Field(default=True)
    BILLING_READY_STREAM: str = Field(default="billing:tasks:ready")
    BILLING_READY_GROUP: str = Field(default="billingexecutors")
    MEDIA_JOB_LOCAL_SWEEP_ENABLED: bool = Field(default=False)
    # Через сколько секунд «висящего» pending-платежа ставить перепроверку.
    BILLING_PAY_RECHECK_AFTER: int = Field(default=900)
    # Интервал авто-перепроверок платежа (сек) и их предел до статуса wait.
    BILLING_PAY_RECHECK_INTERVAL: int = Field(default=300)
    BILLING_PAY_RECHECK_MAX: int = Field(default=5)
    # Сколько секунд промокод держится за неоплаченным заказом. Резерв
    # освобождается по TTL, платёжным fail/cancel или при погашении.
    PROMO_RESERVATION_TTL_SEC: int = Field(default=3600, ge=60, le=604800)
    # Ключи Valkey для очереди задач и распределённого лока планировщика.
    BILLING_ATTEMPTS_KEY: str = Field(default="billing:pay_attempts")
    # Предел одновременно обрабатываемых задач за одну итерацию (backpressure).
    BILLING_CONCURRENCY: int = Field(default=4)
    # Dead-letter очередь и предел попыток исполнения задачи биллинга.
    BILLING_QUEUE_DLQ: str = Field(default="billing:queue:dead")
    # Lease на processing-строку scheduled_tasks и reclaim PEL billing-consumer.
    # Короткий lease безопасен: consumer продлевает его heartbeat'ом во время
    # долгих Lua-вызовов, а после kill задача восстанавливается быстрее.
    BILLING_TASK_LEASE_SEC: int = Field(default=45, ge=30, le=3600)
    BILLING_RECLAIM_IDLE_MS: int = Field(default=30_000, ge=1000, le=600_000)
    # TTL ключа идемпотентности создания заказа (сек).
    IDEMPOTENCY_TTL_SEC: int = Field(default=86_400, ge=60, le=2_592_000)

    # Реферальная программа: глобальный процент отчислений рефереру (%).
    REFERRAL_PERCENT: int = Field(default=0)

    # Хранилище файлов (медиа товаров, аватарки, иконки)
    STORAGE_BACKEND: str = Field(default="fs")
    EMAIL_SYNC_TO_FS: bool | None = Field(default=None)
    S3_ENDPOINT: str | None = Field(default=None)
    S3_BUCKET: str | None = Field(default=None)
    S3_REGION: str | None = Field(default=None)
    S3_KEY: str | None = Field(default=None)
    S3_SECRET: str | None = Field(default=None)
    S3_SECRET_FILE: str | None = Field(default=None)
    S3_PUBLIC_URL: str | None = Field(default=None)

    # Кэш / TTL / лимиты (дехардкод)
    SETTINGS_CACHE_TTL: int = Field(default=300)
    # TTL кода подтверждения email и сброса пароля (сидится в settings как
    # mail.code_ttl, далее берётся из БД).
    VERIFY_TOKEN_TTL: int = Field(default=3600)
    OAUTH_STATE_TTL: int = Field(default=600)
    # Лимит строк в самоочищающихся таблицах (логи).
    LOG_ROW_LIMIT: int = Field(default=1_000_000)

    # Журнал фактов о тасках (lua/media) — наблюдаемость, независима от OTEL
    TASKLOG_MAXLEN: int = Field(default=500)
    TASKLOG_TTL: int = Field(default=604_800)  # 7 дней
    TASKLOG_ARCHIVE_MODE: str = Field(default="all")  # all | errors | off
    TASKLOG_ARCHIVE_STREAM: str = Field(default="tasklog:archive")
    TASKLOG_ARCHIVE_GROUP: str = Field(default="tasklog:archivers")
    TASKLOG_ARCHIVE_BATCH: int = Field(default=100, ge=1, le=500)
    TASKLOG_ARCHIVE_BLOCK_MS: int = Field(default=2000, ge=100, le=30_000)
    # Безопасный retention Valkey Streams: XTRIM MINID только по acked
    # (last-delivered-id + минимальный pending) всех consumer group.
    STREAM_RETENTION_ENABLED: bool = Field(default=True)
    STREAM_RETENTION_INTERVAL_SEC: int = Field(default=30, ge=5, le=3600)
    # Фоновый сборщик эксплуатационных метрик пула/очередей/стримов/Argon2.
    OBSERVABILITY_COLLECTOR_ENABLED: bool = Field(default=True)
    OBSERVABILITY_INTERVAL_SEC: int = Field(default=15, ge=5, le=300)

    # Account SSE (realtime account events; polling remains the fallback).
    SSE_ENABLED: bool = Field(default=True)
    SSE_HEARTBEAT_SEC: int = Field(default=15, ge=5, le=60)
    SSE_AUTH_RECHECK_SEC: int = Field(default=30, ge=10, le=300)
    SSE_MAX_LIFETIME_SEC: int = Field(default=300, ge=60, le=3600)
    SSE_MAX_CONNECTIONS_PER_ACCOUNT: int = Field(default=5, ge=1, le=50)
    SSE_MAX_CONNECTIONS_PER_IP: int = Field(default=50, ge=1, le=500)

    # Загрузка медиа
    # Порог «маленького» файла (аватарки/иконки): до него хватает media.upload.image,
    # выше - нужно право media.upload.video.
    MEDIA_SMALL_MAX_BYTES: int = Field(default=1_048_576)  # 1 MiB
    # Жёсткий потолок размера любого загружаемого файла.
    MEDIA_MAX_BYTES: int = Field(default=524_288_000)  # 500 MiB (media.upload.video)
    # Лимит загрузок в час для обычных пользователей (без media.upload.video);
    # у аккаунтов с media.upload.video часовой лимит не применяется вовсе.
    MEDIA_UPLOADS_PER_HOUR: int = Field(default=30)
    # Максимум медиа-файлов на пользователя (обычная роль); превышение —
    # жёсткий отказ при загрузке нового файла (без media.upload.video/
    # admin.media.upload лимит не применяется).
    USER_MEDIA_LIMIT: int = Field(default=5)
    # Суммарный объём хранимых медиа на аккаунт ( HIGH-2 —
    # media.upload.video раньше не имел потолка на общий объём вообще).
    MEDIA_QUOTA_IMAGE_BYTES: int = Field(default=52_428_800)  # 50 MiB
    MEDIA_QUOTA_VIDEO_BYTES: int = Field(default=2_147_483_648)  # 2 GiB
    # Стрим задач медиа (конвертация/удаление) в Valkey.
    MEDIA_TASK_STREAM: str = Field(default="media:tasks")
    MEDIA_GROUP: str = Field(default="mediaworkers")
    # Приблизительный потолок длины media:tasks (см. LUA_TASK_STREAM_MAXLEN выше).
    MEDIA_TASK_STREAM_MAXLEN: int = Field(default=10_000)
    # Стрим результатов конвертации: mediaworker публикует готовое медиа, billing
    # (владелец схемы БД) его потребляет и записывает. Consumer-группа шардирует
    # нагрузку между инстансами billing (каждый результат обрабатывается один раз).
    MEDIA_RESULT_STREAM: str = Field(default="media:results")
    MEDIA_RESULT_GROUP: str = Field(default="billingmedia")
    # TTL статуса конвертации в Valkey (сек).
    MEDIA_STATUS_TTL: int = Field(default=3600)
    # Бан IP при фейковом Content-Length (сек).
    MEDIA_BAN_SECONDS: int = Field(default=180)
    # Dead-letter очереди и пределы попыток для медиа-задач/результатов.
    MEDIA_TASK_DLQ: str = Field(default="media:tasks:dead")
    MEDIA_TASK_MAX_ATTEMPTS: int = Field(default=5)
    MEDIA_RESULT_DLQ: str = Field(default="media:results:dead")
    MEDIA_RESULT_MAX_ATTEMPTS: int = Field(default=5)
    # Стрим переходов статуса (queued/processing/ready/failed/...) медиа-задач:
    # mediaworker публикует их из того же места, где пишет Valkey `TaskLog`
    # (см. models/worker_jobs.py) — billing строит по ним authoritative
    # `worker_jobs`/`worker_job_events`, не только Valkey `media:status:*`.
    MEDIA_JOB_EVENTS_STREAM: str = Field(default="media:job_events")
    MEDIA_JOB_EVENTS_GROUP: str = Field(default="billingjobevents")
    MEDIA_JOB_EVENTS_MAXLEN: int = Field(default=10_000)
    # Джобы без обновления state дольше этого порога — sweep в `stale`.
    MEDIA_JOB_STALE_AFTER_SEC: int = Field(default=1800)

    # Rate limiting (Valkey, fixed window)
    RATE_LIMIT_ENABLED: bool = Field(default=True)
    RATE_LIMIT_DEFAULT_MAX: int = Field(default=60)
    RATE_LIMIT_DEFAULT_WINDOW: int = Field(default=60)
    # Вход/регистрация (анти-брутфорс).
    RATE_LIMIT_AUTH_MAX: int = Field(default=10)
    RATE_LIMIT_AUTH_WINDOW: int = Field(default=60)
    # Запрос писем верификации/сброса (анти-спам).
    RATE_LIMIT_MAIL_MAX: int = Field(default=3)
    RATE_LIMIT_MAIL_WINDOW: int = Field(default=3600)
    # Чувствительные действия (покупки, активация промокодов, выдачи).
    RATE_LIMIT_SENSITIVE_MAX: int = Field(default=20)
    RATE_LIMIT_SENSITIVE_WINDOW: int = Field(default=60)

    # WS pre-auth: окно ожидания первого фрейма с токеном (см. apiws/authctx.py)
    # и лимит одновременных pre-auth соединений на IP — иначе тривиальный
    # resource exhaustion: открыть много сокетов и не слать токен (AUDIT §3.1).
    WS_HANDSHAKE_TIMEOUT_SEC: int = Field(default=10)
    WS_PREAUTH_MAX_PER_IP: int = Field(default=20)
    # Лимит размера входящего WS-фрейма (байт) — большой payload не должен
    # парситься json.loads без ограничения (AUDIT §3.2).
    WS_MAX_FRAME_BYTES: int = Field(default=16 * 1024)

    # Доверенные reverse-proxy (CSV IP/CIDR). По умолчанию пусто — X-Forwarded-For
    # полностью игнорируется, идентификатор клиента для rate-limit — только
    # `request.client.host` (реальный TCP-peer). Если задано — ASGI-миддлварь
    # уровня Starlette подменяет client host на адрес из X-Forwarded-For, но
    # **только** когда непосредственный peer входит в этот список (иначе подмена
    # заголовка клиентом напрямую не даёт обойти лимит).
    TRUSTED_PROXIES: str = Field(default="")

    # Разрешённые CORS origin'ы (CSV, например "https://admin.example.com, https://app.example.com").
    # Пусто по умолчанию -> CORSMiddleware не
    # подключается вовсе (поведение как раньше: без явных CORS-заголовков).
    # Нужно, если admin/client UI обращается к billing с другого домена/порта
    # через fetch()/XHR (не требуется для простой отдачи `<img>`/`<video>`).
    CORS_ORIGINS: str = Field(default="")

    # Наблюдаемость: метрики Prometheus (/metrics) и трейсинг OpenTelemetry.
    # Метрики: эндпоинт /metrics включён по умолчанию (METRICS_ENABLED=false — снят).
    METRICS_ENABLED: bool = Field(default=True)
    # Токен для доступа к /metrics (заголовок X-Metrics-Token). Основная защита —
    # сетевая (реверс-прокси не проксирует /metrics наружу, см. deploy/Caddyfile);
    # токен — дополнительный рубеж на случай прямого доступа к порту контейнера.
    # Если не задан — эндпоинт не защищён токеном (полагаемся только на сеть).
    METRICS_TOKEN: str | None = Field(default=None)
    # Лимит частоты обращений к /metrics (та же sliding-window реализация, что и
    # для остальных лимитов, см. security/ratelimit.py) — не даёт перебирать
    # METRICS_TOKEN подбором и просто заваливать эндпоинт запросами.
    METRICS_RATE_LIMIT_MAX: int = Field(default=120)
    METRICS_RATE_LIMIT_WINDOW: int = Field(default=60)
    # Трейсинг OpenTelemetry. Выключен по умолчанию: включается флагом и требует
    # заданного OTLP-эндпоинта коллектора/Jaeger. Когда выключен — нулевой оверхед
    # (провайдер не ставится, инструментация не применяется).
    OTEL_ENABLED: bool = Field(default=False)
    # OTLP-эндпоинт коллектора (например, Jaeger): grpc — host:4317, http — :4318.
    OTEL_EXPORTER_OTLP_ENDPOINT: str | None = Field(default=None)
    # Протокол экспорта спанов: grpc (по умолчанию) либо http/protobuf.
    OTEL_EXPORTER_OTLP_PROTOCOL: str = Field(default="grpc")
    # Плейнтекст (без TLS) для grpc-экспорта — по умолчанию true, т.к. коллектор/Jaeger
    # обычно живёт во внутренней сети без TLS. В проде с TLS-коллектором — false.
    OTEL_EXPORTER_OTLP_INSECURE: bool = Field(default=True)
    # Имя сервиса в трейсах (по умолчанию — имя приложения).
    OTEL_SERVICE_NAME: str | None = Field(default=None)

    # РАЗОВЫЕ ENV (seed -> settings)

    # SMTP (сидится в settings при первом запуске)
    SMTP_HOST: str | None = Field(default=None)
    SMTP_PORT: int = Field(default=587)
    SMTP_USER: str | None = Field(default=None)
    SMTP_PASS: str | None = Field(default=None)
    SMTP_PASS_FILE: str | None = Field(default=None)
    SMTP_FROM: str | None = Field(default=None)
    SMTP_FROM_NAME: str | None = Field(default=None)
    SMTP_TLS: bool = Field(default=True)
    SMTP_ENCRYPTION: str | None = Field(default=None)
    SMTP_TIMEOUT: int = Field(default=10)
    MAIL_DRIVER: str = Field(default="smtp")
    MAIL_LUA_SCRIPT_ID: int | None = Field(default=None)
    MAIL_LUA_SCRIPT_VERSION: str | None = Field(default=None)
    KEYS_LOW_THRESHOLD: int = Field(default=5)

    # Имена базовых ролей (seed -> settings)
    ROLE_OWNER: str = Field(default="owner")
    ROLE_ADMIN: str = Field(default="admin")
    ROLE_MANAGER: str = Field(default="manager")
    ROLE_SUPPORT: str = Field(default="support") # зарезервированная роль
    ROLE_MEDIA: str = Field(default="media") # зарезервированная роль
    # Роль обычного (верифицированного) пользователя.
    ROLE_USER: str = Field(default="user")
    # Роль только что зарегистрированного пользователя (email не подтверждён).
    ROLE_GUEST: str = Field(default="guest")
    # Роль заблокированного пользователя (только просмотр своего профиля/бан-флаг).
    ROLE_BANNED: str = Field(default="banned")

    # Названия UI (seed -> settings)
    UI_ADMIN_NAME: str = Field(default="SaviorBill Admin")
    UI_CLIENT_NAME: str = Field(default="SaviorBill Client")

    # Bootstrap owner (создаётся при первом запуске)
    OWNER_LOGIN: str | None = Field(default=None)
    OWNER_PASS: str | None = Field(default=None)
    OWNER_EMAIL: str | None = Field(default=None)

    model_config = SettingsConfigDict(
        env_file=(".env", ".env.dev"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def _resolve_paths(self) -> "AppConfig":
        """Достроить пути из DATA_DIR, если не заданы явно."""
        if not self.LUA_SCRIPTS_DIR:
            self.LUA_SCRIPTS_DIR = str(Path(self.DATA_DIR) / "lua")
        if not self.EMAIL_TEMPLATES_DIR:
            self.EMAIL_TEMPLATES_DIR = str(Path(self.DATA_DIR) / "email")
        if not self.PLUGINS_DIR:
            self.PLUGINS_DIR = str(Path(self.DATA_DIR) / "plugins")
        if not self.SECRETS_KEY_PATH:
            # Мастер-ключ SecBox — billing-only (не должен монтироваться в data/ для воркеров).
            self.SECRETS_KEY_PATH = str(Path(self.PRIVATE_DATA_DIR) / "secret.key")
        if not self.AUTH_SESSION_HASH_KEY_FILE:
            self.AUTH_SESSION_HASH_KEY_FILE = str(
                Path(self.PRIVATE_DATA_DIR) / "auth_session_hash.key"
            )
        if not self.JWT_PRIVATE_KEY_FILE:
            self.JWT_PRIVATE_KEY_FILE = str(
                Path(self.PRIVATE_DATA_DIR) / "jwt_private.pem"
            )
        if not self.JWT_PUBLIC_KEY_FILE:
            # В общей data/ — публичный ключ не секрет,
            # его читает и mediaworker для верификации access-токенов.
            self.JWT_PUBLIC_KEY_FILE = str(
                Path(self.DATA_DIR) / "keys" / "jwt_public.pem"
            )
        # kid и предыдущий публичный ключ — тоже не секреты, лежат рядом с
        # текущим публичным ключом в общей data/ (нужны mediaworker для
        # верификации по key ring).
        if not self.JWT_KID_FILE:
            self.JWT_KID_FILE = str(Path(self.DATA_DIR) / "keys" / "jwt_kid.txt")
        if not self.JWT_PUBLIC_KEY_PREV_FILE:
            self.JWT_PUBLIC_KEY_PREV_FILE = str(
                Path(self.DATA_DIR) / "keys" / "jwt_public_prev.pem"
            )
        if not self.JWT_KID_PREV_FILE:
            self.JWT_KID_PREV_FILE = str(
                Path(self.DATA_DIR) / "keys" / "jwt_kid_prev.txt"
            )
        if not self.LUA_SERVICE_TOKEN_FILE:
            self.LUA_SERVICE_TOKEN_FILE = str(
                Path(self.DATA_DIR) / "keys" / "lua_service.token"
            )
        return self

    @model_validator(mode="after")
    def _validate_cookie_domains(self) -> "AppConfig":
        """DOMAIN и MEDIA_DOMAIN должны быть под одним регистрируемым доменом.

        Auth-cookie (``sb_access``/``sb_refresh``, см. ``security/sec/cookies.py``)
        ставится с ``Domain=<корневой домен>``, чтобы её видели оба сервиса
        (billing и mediaworker) на разных поддоменах. Поддомены — любые,
        но сам корневой домен должен совпадать, иначе cookie для одного
        сервиса не долетит до другого (тихая поломка авторизации после
        деплоя) — лучше не запускаться вовсе.
        """
        d1 = _root_domain(self.DOMAIN)
        d2 = _root_domain(self.MEDIA_DOMAIN)
        if d1 and d2 and d1 != d2:
            loopback_hosts = {"localhost", "127.0.0.1", "::1"}
            if not (d1 in loopback_hosts and d2 in loopback_hosts):
                raise ValueError(
                    f"DOMAIN ({self.DOMAIN!r}) и MEDIA_DOMAIN ({self.MEDIA_DOMAIN!r}) "
                    f"должны быть поддоменами одного корневого домена (сейчас "
                    f"{d1!r} != {d2!r}) — иначе auth-cookie не будет видна "
                    "одновременно billing и mediaworker"
                )
        return self

    @model_validator(mode="after")
    def _validate_cors(self) -> "AppConfig":
        """Отклонить конфигурацию, невалидную по спецификации CORS.

        ``app.py`` всегда включает ``allow_credentials=True`` при
        подключении ``CORSMiddleware`` — вместе с ``Access-Control-Allow-Origin: *``
        это запрещено спецификацией fetch/CORS (браузер сам отбросит такой
        ответ), а до этой проверки ошибка конфигурации была бы видна только
        как загадочно не работающий CORS в браузере.
        """
        origins = [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
        if "*" in origins:
            raise ValueError(
                "CORS_ORIGINS=* недопустим вместе с allow_credentials=True "
                "(всегда включён) — укажите конкретные origin'ы"
            )
        return self

    @property
    def trusted_proxies_list(self) -> list[str]:
        """`TRUSTED_PROXIES` как список непустых IP/CIDR (CSV → list)."""
        return [p.strip() for p in self.TRUSTED_PROXIES.split(",") if p.strip()]

    def jwt_public_keys(self) -> dict[str, str]:
        """Key ring для верификации JWT: ``{kid: публичный_ключ_PEM}``.

        Содержит текущий ключ и (если есть, в течение grace-периода после
        ротации) предыдущий — так проверка токенов, выпущенных до ротации,
        продолжает работать до их естественного истечения.
        """
        keys: dict[str, str] = {}
        if self.JWT_KID and self.JWT_PUBLIC_KEY:
            keys[self.JWT_KID] = self.JWT_PUBLIC_KEY
        if self.JWT_KID_PREV and self.JWT_PUBLIC_KEY_PREV:
            keys[self.JWT_KID_PREV] = self.JWT_PUBLIC_KEY_PREV
        return keys

    @property
    def cors_origins_list(self) -> list[str]:
        """`CORS_ORIGINS` как список непустых origin'ов (CSV → list)."""
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def media_docs_url(self) -> str:
        """Публичный URL OpenAPI-документации mediaworker."""
        base = self.MEDIA_PUBLIC_URL
        if not base:
            base = (
                f"https://{self.MEDIA_DOMAIN}"
                if self.MEDIA_DOMAIN
                else (
                    self.MEDIA_PUBLIC_URL
                    if self.MEDIA_PUBLIC_URL
                    else self.MEDIAWORKER_URL
                )
            )
        return f"{base.rstrip('/')}/api/media/docs"

    @property
    def cookie_domain(self) -> str | None:
        """``Domain`` для auth-cookie: корневой домен из ``DOMAIN``/``MEDIA_DOMAIN``.

        ``None`` в чистом dev без заданных доменов (localhost) — тогда
        ``Set-Cookie`` не указывает ``Domain`` вовсе, и cookie видна только
        хосту, который её выставил (обычный дефолт браузера).
        """
        return _root_domain(self.DOMAIN) or _root_domain(self.MEDIA_DOMAIN)

    @property
    def data_path(self) -> Path:
        """Корень монтируемой папки данных."""
        return Path(self.DATA_DIR)

    @property
    def keys_dir(self) -> Path:
        """Папка для ключей шифрования (создаётся при необходимости)."""
        return self.data_path / "keys"

    @property
    def instance_id(self) -> str:
        """Уникальный идентификатор процесса-инстанса (для имён консьюмеров).

        Используется как имя консьюмера в Valkey consumer-группах, чтобы при
        горизонтальном масштабировании инстансы не делили одно имя (иначе ломается
        учёт pending/claim). Стабилен в пределах процесса (hostname + pid).
        """
        import os
        import socket

        return f"{socket.gethostname()}-{os.getpid()}"

    @property
    def plugins_dir(self) -> Path:
        """Папка плагинов ядра."""
        return Path(self.PLUGINS_DIR)

    @property
    def uploads_dir(self) -> Path:
        """Папка для загружаемых файлов (бэкенд fs)."""
        return self.data_path / "uploads"

    @property
    def media_dir(self) -> Path:
        """Публичная папка готовых медиа (отдаёт Caddy), бэкенд fs."""
        return self.data_path / "media"

    @property
    def secret_key_file(self) -> Path:
        """Файл с автогенерируемым ключом шифрования секретов."""
        return Path(self.SECRETS_KEY_PATH)

    @property
    def db_url(self) -> URL:
        """URL для подключения к БД (с поддержкой файла пароля)."""
        password = self.DB_PASS
        if not password and self.DB_PASS_FILE:
            try:
                password = Path(self.DB_PASS_FILE).read_text(encoding="utf-8").strip()
            except OSError:
                password = None
        return URL.create(
            drivername=self.DB_DRIVER,
            username=self.DB_USER,
            password=password,
            host=self.DB_HOST,
            port=self.DB_PORT,
            database=self.DB_NAME,
        )

    @property
    def email_sync_to_fs(self) -> bool:
        if self.EMAIL_SYNC_TO_FS is not None:
            return self.EMAIL_SYNC_TO_FS
        return (self.STORAGE_BACKEND or "fs").lower() == "fs"

    @property
    def s3_secret(self) -> str | None:
        if self.S3_SECRET:
            return self.S3_SECRET
        if self.S3_SECRET_FILE:
            try:
                return Path(self.S3_SECRET_FILE).read_text(encoding="utf-8").strip() or None
            except OSError:
                return None
        return None

    @property
    def valkey_url(self) -> str:
        """URL для подключения к Valkey."""
        return f"redis://{self.VALKEY_HOST}:{self.VALKEY_PORT}/{self.VALKEY_DB}"
