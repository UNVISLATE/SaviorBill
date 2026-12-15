"""Бизнес-метрики Prometheus (не HTTP-трафик — тот берёт instrumentator)."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

worker_jobs_pending = Gauge(
    "worker_jobs_pending",
    "Число джоб в processing/queued по последнему известному состоянию",
    ["kind"],
)

worker_jobs_reclaimed_total = Counter(
    "worker_jobs_reclaimed_total",
    "Джобы, помеченные stale после превышения MEDIA_JOB_STALE_AFTER_SEC",
    ["kind"],
)

worker_jobs_failed_total = Counter(
    "worker_jobs_failed_total",
    "Джобы, завершившиеся ошибкой",
    ["kind", "op"],
)

lua_script_duration_seconds = Histogram(
    "lua_script_duration_seconds",
    "Время выполнения lua-скрипта (полный RPC через LuaBus, включая ожидание ответа)",
    ["slug"],
)

bus_signature_rejected_total = Counter(
    "bus_signature_rejected_total",
    "Сообщения шины (Valkey Stream), отклонённые из-за неверной HMAC-подписи",
    ["bus"],
)

valkey_degraded_total = Counter(
    "valkey_degraded_total",
    "Запросы, обслуженные в деградированном режиме из-за недоступности Valkey "
    "(rate-limit/lockout/трекинг сессий пропущены)",
    ["component"],
)

dlq_pending = Gauge(
    "dlq_pending",
    "Задачи в мёртвых очередях (исчерпали попытки и ждут ручного разбора)",
    ["queue"],
)

trigger_failures_total = Counter(
    "trigger_failures_total",
    "Действия триггеров, исчерпавшие попытки и не выполнившиеся",
    ["event", "action"],
)

refresh_token_reuse_total = Counter(
    "refresh_token_reuse_total",
    "Refresh tokens rejected because their jti was already consumed or revoked",
)

db_pool_timeouts_total = Counter(
    "db_pool_timeouts_total",
    "HTTP-запросы, завершившиеся 503 из-за таймаута пула соединений БД",
)

db_pool_checkout_seconds = Histogram(
    "db_pool_checkout_seconds",
    "Время ожидания/получения соединения из SQLAlchemy pool",
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

db_pool_connections = Gauge(
    "db_pool_connections",
    "Состояние SQLAlchemy пула соединений",
    ["state"],
)

orders_pending_total = Gauge(
    "orders_pending_total",
    "Заказы user_services в pending/provisioning",
)

orders_pending_oldest_age_seconds = Gauge(
    "orders_pending_oldest_age_seconds",
    "Возраст самого старого заказа в pending/provisioning (сек)",
)

scheduled_tasks_total = Gauge(
    "scheduled_tasks_total",
    "Задачи scheduled_tasks по статусам",
    ["status"],
)

scheduled_tasks_lease_expired_total = Gauge(
    "scheduled_tasks_lease_expired_total",
    "Задачи dispatched/processing с истёкшим locked_until",
)

stream_length = Gauge(
    "stream_length",
    "XLEN Valkey Stream",
    ["stream"],
)

stream_pending = Gauge(
    "stream_pending",
    "PEL pending consumer group",
    ["stream", "group"],
)

stream_backlog = Gauge(
    "stream_backlog",
    "Необработанный backlog consumer group: lag + pending",
    ["stream", "group"],
)

lua_resp_keys = Gauge(
    "lua_resp_keys",
    "Количество персональных ключей ответов lua:resp:*",
)

lua_resp_keys_without_ttl = Gauge(
    "lua_resp_keys_without_ttl",
    "Ключи lua:resp:* без положительного TTL (утечка)",
)

argon2_active = Gauge(
    "argon2_active",
    "Активные операции Argon2id в процессе",
)

argon2_concurrency = Gauge(
    "argon2_concurrency",
    "Настроенный лимит concurrency Argon2id",
)

__all__ = [
    "worker_jobs_pending",
    "worker_jobs_reclaimed_total",
    "worker_jobs_failed_total",
    "lua_script_duration_seconds",
    "bus_signature_rejected_total",
    "valkey_degraded_total",
    "dlq_pending",
    "trigger_failures_total",
    "refresh_token_reuse_total",
    "db_pool_timeouts_total",
    "db_pool_checkout_seconds",
    "db_pool_connections",
    "orders_pending_total",
    "orders_pending_oldest_age_seconds",
    "scheduled_tasks_total",
    "scheduled_tasks_lease_expired_total",
    "stream_length",
    "stream_pending",
    "stream_backlog",
    "lua_resp_keys",
    "lua_resp_keys_without_ttl",
    "argon2_active",
    "argon2_concurrency",
]
