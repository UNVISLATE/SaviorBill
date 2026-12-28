from contextlib import asynccontextmanager

from fastapi import FastAPI

from dependencies.db import create_db_engine, create_db_sessionmaker
from dependencies.valkey import create_valkey_client
from services.billing_consumer import BillingTaskConsumer
from services.stream_retention import StreamRetention
from services.task_log_archive import TaskLogArchiver
from services.media_results import MediaResults
from services.media_job_events import MediaJobEvents
from services.stats_broadcaster import StatsBroadcaster
from core.config import AppConfig
from bootstrap import bootstrap
from bootstrap.init import init_system
from bootstrap.safety import check_dangerous_defaults
from utils.openapi import document_perms
from security.sec.secrets.resolve import resolve_secrets
from security.sec.pwd import configure_argon2_from_config
from telemetry.task_log import TaskLog
from telemetry.otel import instrument_sqlalchemy, instrument_valkey
from telemetry.instance_metrics import LuaMetricsCollector, SelfMetricsPusher
from telemetry.runtime_metrics import RuntimeMetricsCollector

from plugins.manager import PluginMngr
from api import api_router
from apiws import apiws_router


def _prepare_storage(config: AppConfig) -> None:
    """Создать монтируемые папки и разрешить секреты через выбранный бэкенд."""
    config.keys_dir.mkdir(parents=True, exist_ok=True)
    if config.STORAGE_BACKEND == "fs":
        config.uploads_dir.mkdir(parents=True, exist_ok=True)
    # Все секреты — внешние ресурсы (файлы/менеджер). Создаём при отсутствии.
    resolve_secrets(config)


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = AppConfig()
    # Прежде чем трогать БД/Valkey — убедиться, что не остались опасные
    # плейсхолдеры из .env.example (см. bootstrap/safety.py).
    check_dangerous_defaults(config)
    _prepare_storage(config)
    configure_argon2_from_config(config)
    app.state.settings = config

    app.state.db_engine = create_db_engine(
        config.db_url,
        pool_size=config.DB_POOL_SIZE,
        max_overflow=config.DB_MAX_OVERFLOW,
        pool_timeout=config.DB_POOL_TIMEOUT,
        pool_recycle=config.DB_POOL_RECYCLE,
    )
    app.state.db_sessionmaker = create_db_sessionmaker(app.state.db_engine)
    app.state.valkey = create_valkey_client(config.valkey_url)
    # Публикуем публичный key-ring (auth:jwks) в Valkey, чтобы mediaworker
    # мог верифицировать JWT в мульти-серверном кластере без общего data/keys/.
    try:
        import json as _json

        await app.state.valkey.set(
            "auth:jwks",
            _json.dumps({"keys": config.jwt_public_keys()}),
        )
    except Exception:  # noqa: BLE001 — fallback на локальные файлы сохраняется
        pass
    app.state.task_log = TaskLog(
        app.state.valkey,
        max_len=config.TASKLOG_MAXLEN,
        ttl=config.TASKLOG_TTL,
        archive_mode=config.TASKLOG_ARCHIVE_MODE,
        archive_stream=config.TASKLOG_ARCHIVE_STREAM,
    )

    # Автоинструментация запросов к БД (no-op, если трейсинг выключен).
    instrument_sqlalchemy(app.state.db_engine, config)
    instrument_valkey(app.state.valkey, config)

    # Первичная инициализация (один раз) и per-run проверки — независимые модули.
    await init_system(config, app.state.db_sessionmaker, app.state.valkey)
    await bootstrap(config, app.state.db_sessionmaker, app.state.valkey)

    # Диагностика Lua: файлы в PRIVATE_DATA_DIR + метаданные в БД + retention.
    from services.lua_diagnostics import LuaDiagnosticsCleaner, LuaDiagnosticsSvc
    from services.notifications import NotificationCleaner

    app.state.lua_diagnostics = LuaDiagnosticsSvc(
        config, app.state.db_sessionmaker
    )
    app.state.lua_diagnostics_cleaner = LuaDiagnosticsCleaner(
        app.state.lua_diagnostics
    )
    await app.state.lua_diagnostics_cleaner.start()

    app.state.notifications_cleaner = NotificationCleaner(app.state.db_sessionmaker)
    await app.state.notifications_cleaner.start()

    # Консьюмер готовых задач планировщика (scheduler -> billing:tasks:ready).
    app.state.billing_consumer = BillingTaskConsumer(
        app.state.db_sessionmaker,
        app.state.valkey,
        config,
        app.state.task_log,
        diagnostics_sink=app.state.lua_diagnostics.save,
    )
    await app.state.billing_consumer.start()

    app.state.task_log_archiver = TaskLogArchiver(
        app.state.db_sessionmaker,
        app.state.valkey,
        config,
    )
    await app.state.task_log_archiver.start()

    app.state.stream_retention = StreamRetention(
        app.state.valkey,
        config,
    )
    await app.state.stream_retention.start()

    app.state.runtime_metrics = RuntimeMetricsCollector(
        app.state.db_sessionmaker,
        app.state.db_engine,
        app.state.valkey,
        config,
    )
    await app.state.runtime_metrics.start()

    # Консьюмер результатов конвертации медиа (mediaworker -> billing пишет в БД).
    app.state.media_results = MediaResults(
        app.state.db_sessionmaker,
        app.state.valkey,
        config,
    )
    await app.state.media_results.start()

    # Консьюмер переходов статуса медиа-задач -> worker_jobs (см. models/worker_jobs.py).
    app.state.media_job_events = MediaJobEvents(
        app.state.db_sessionmaker,
        app.state.valkey,
        config,
    )
    await app.state.media_job_events.start()

    # Переэкспорт метрик LuaWorker (push в Valkey -> Prometheus Gauge, см.
    # telemetry/instance_metrics.py).
    if config.LUA_METRICS_COLLECTOR_ENABLED:
        app.state.lua_metrics = LuaMetricsCollector(app.state.valkey, config)
        await app.state.lua_metrics.start()
    else:
        app.state.lua_metrics = None

    # Собственный heartbeat billing (см. §1: billing тоже виден в списке
    # инстансов наравне с media/lua, читает api/v1/system/stats.py).
    app.state.self_metrics = SelfMetricsPusher(app.state.valkey, config)
    await app.state.self_metrics.start()

    # Единый фоновый поллер снапшота инстансов для WS system/stats — вместо
    # отдельного Valkey-запроса на каждого клиента.
    app.state.stats_broadcaster = StatsBroadcaster(app.state.valkey, config)
    await app.state.stats_broadcaster.start()

    # Менеджер плагинов ядра (Core Plugins Engine)
    app.state.plugin_mngr = PluginMngr(
        app,
        config.plugins_dir,
        app.state.db_sessionmaker,
        app.state.valkey,
        config,
    )
    await app.state.plugin_mngr.initialize()

    app.include_router(api_router)
    app.include_router(apiws_router)
    # Роуты добавлены — задокументировать требуемые права в OpenAPI.
    document_perms(app)

    try:
        yield
    finally:
        if getattr(app.state, "plugin_mngr", None) is not None:
            for slug in list(app.state.plugin_mngr.active_plugins.keys()):
                try:
                    await app.state.plugin_mngr.unload_plugin(slug)
                except Exception:  # noqa: BLE001
                    pass
        await app.state.stats_broadcaster.stop()
        await app.state.self_metrics.stop()
        if app.state.lua_metrics is not None:
            await app.state.lua_metrics.stop()
        await app.state.media_job_events.stop()
        await app.state.media_results.stop()
        await app.state.runtime_metrics.stop()
        await app.state.stream_retention.stop()
        await app.state.task_log_archiver.stop()
        await app.state.billing_consumer.stop()
        await app.state.notifications_cleaner.stop()
        await app.state.lua_diagnostics_cleaner.stop()
        await app.state.valkey.aclose()
        await app.state.db_engine.dispose()
