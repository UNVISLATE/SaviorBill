"""Конфигурация mediaworker (pydantic_settings, тот же .env что у billing)."""

from __future__ import annotations

import os
import socket
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_consumer() -> str:
    """Уникальное имя консьюмера на инстанс (hostname-pid)."""
    return f"{socket.gethostname()}-{os.getpid()}"


class Config(BaseSettings):
    """Настройки процесса mediaworker."""

    # --- HTTP-сервер ---
    MEDIA_HOST: str = Field(default="0.0.0.0")
    MEDIA_PORT: int = Field(default=8001)

    # --- Valkey / Redis ---
    VALKEY_HOST: str = Field(default="valkey")
    VALKEY_PORT: int = Field(default=6379)
    VALKEY_DB: int = Field(default=0)

    # --- Папка данных ---
    DATA_DIR: str = Field(default="/app/data")

    # --- PostgreSQL (только SELECT — схемой владеет billing) ---
    DB_USER: str = Field(default="saviorbill")
    DB_PASS: str | None = Field(default=None)
    DB_PASS_FILE: str | None = Field(default=None)
    DB_HOST: str = Field(default="db")
    DB_PORT: int = Field(default=5432)
    DB_NAME: str = Field(default="saviorbill")
    # Явный DSN — переопределяет сборку из DB_* (необязателен).
    DB_DSN: str | None = Field(default=None)

    # --- JWT (billing подписывает access-токены RS256; mediaworker хранит
    # только публичный ключ, читаемый из общего DATA_DIR/keys/) ---
    JWT_PUBLIC_KEY: str | None = Field(default=None)
    JWT_PUBLIC_KEY_FILE: str | None = Field(default=None)
    # kid текущего ключа + предыдущий ключ (grace-период после ротации на
    # billing) — все не секреты, читаются из общего DATA_DIR.
    JWT_KID: str | None = Field(default=None)
    JWT_KID_FILE: str | None = Field(default=None)
    JWT_PUBLIC_KEY_PREV: str | None = Field(default=None)
    JWT_PUBLIC_KEY_PREV_FILE: str | None = Field(default=None)
    JWT_KID_PREV: str | None = Field(default=None)
    JWT_KID_PREV_FILE: str | None = Field(default=None)
    JWT_ALG: str = Field(default="RS256")
    JWT_ISS: str = Field(default="saviorbill")

    # --- Медиа-стримы Valkey ---
    MEDIA_TASK_STREAM: str = Field(default="media:tasks")
    MEDIA_RESULT_STREAM: str = Field(default="media:results")
    MEDIA_GROUP: str = Field(default="mediaworkers")
    MEDIA_CONSUMER: str = Field(default_factory=_default_consumer)
    # Приблизительный потолок длины стримов (XADD ... MAXLEN ~ N) — без него
    # Valkey Streams растут неограниченно (xack не удаляет записи физически).
    MEDIA_TASK_STREAM_MAXLEN: int = Field(default=10_000)
    MEDIA_RESULT_STREAM_MAXLEN: int = Field(default=10_000)
    # HMAC-ключ подписи сообщений media:tasks/media:results —
    # общий с billing. Пустой = подпись отключена (dev-режим).
    BUS_SIGNING_KEY: str = Field(default="")
    BUS_SIGN_MAX_SKEW_SEC: int = Field(default=86_400)

    # --- Журнал тасков (наблюдаемость, независима от OTEL) ---
    # Кольцевой буфер записей на kind ("media") + TTL всего списка.
    MEDIA_TASKLOG_MAXLEN: int = Field(default=500)
    MEDIA_TASKLOG_TTL: int = Field(default=604_800)  # 7 дней
    # Стрим переходов статуса (queued/processing/ready/failed/...) для billing
    # (см. billing `models/worker_jobs.py`) — публикуется из того же места, что
    # и запись в Valkey TaskLog, чтобы не иметь двух рассинхронизирующихся
    # источников фактов на mediaworker-стороне.
    MEDIA_JOB_EVENTS_STREAM: str = Field(default="media:job_events")
    MEDIA_JOB_EVENTS_MAXLEN: int = Field(default=10_000)

    # --- Realtime-лог сырого вывода ffmpeg/ffprobe (xterm.js в админке) ---
    # Сколько последних запусков (job_id) хранить в списке "недавние" и TTL
    # на метаданные/строки каждого запуска (короткий — это debug-инструмент,
    # не журнал фактов).
    MEDIA_PROCLOG_MAX_JOBS: int = Field(default=50)
    MEDIA_PROCLOG_TTL: int = Field(default=3600)  # 1 час

    # --- Heartbeat/метрики инстанса (§1 ) ---
    # Push собственного CPU%/RSS + текущей джобы в media:metrics:{consumer}
    # (billing переэкспортирует/агрегирует, см. telemetry/instance_metrics.py).
    MEDIA_METRICS_INTERVAL_SEC: int = Field(default=10)
    MEDIA_METRICS_TTL_SEC: int = Field(default=30)

    # --- Квоты и лимиты ---
    MEDIA_STATUS_TTL: int = Field(default=3600)
    MEDIA_BAN_SECONDS: int = Field(default=180)
    MEDIA_KEEP_ORIGINAL: bool = Field(default=False)
    MEDIA_MAX_BYTES: int = Field(default=524_288_000)  # 500 MiB (media.upload.video)
    MEDIA_SMALL_MAX_BYTES: int = Field(default=1_048_576)  # 1 MiB
    MEDIA_UPLOADS_PER_HOUR: int = Field(default=30)
    # Максимум медиа-файлов на пользователя (обычная роль); превышение —
    # жёсткий отказ при загрузке нового файла, без авто-удаления старых.
    USER_MEDIA_LIMIT: int = Field(default=5)
    # Суммарный объём хранимых медиа на аккаунт (§1.4 HIGH-2 раньше
    # у media.upload.video не было вообще никакого потолка на общий объём —
    # только на размер одного файла, т.е. можно было копить 500 MiB файлы
    # без ограничения количества). Реалистичные дефолты: обычный
    # фото-загрузчик (аватар+пара картинок) укладывается в 50 MiB с запасом;
    # видео-тариф — в 2 GiB.
    MEDIA_QUOTA_IMAGE_BYTES: int = Field(default=52_428_800)  # 50 MiB
    MEDIA_QUOTA_VIDEO_BYTES: int = Field(default=2_147_483_648)  # 2 GiB

    # --- Параметры конвертации ---
    MEDIA_WEBP_QUALITY: int = Field(default=82)
    MEDIA_WEBM_CRF: int = Field(default=33)
    # libvpx-vp9 без -cpu-used кодирует на самой медленной (0=лучшее сжатие)
    # скорости — короткий ролик в несколько МБ мог конвертироваться 20+ минут
    # на 100% CPU, из-за чего казалось, что воркер "завис". 4 — разумный
    # компромисс скорость/качество для self-hosted; 5-8 — ещё быстрее, но
    # заметно хуже сжатие.
    MEDIA_WEBM_CPU_USED: int = Field(default=4)
    MEDIA_THUMB_SIZE: int = Field(default=96)
    MEDIA_THUMB_QUALITY: int = Field(default=40)

    # --- Двухшаговая загрузка ---
    MEDIA_UPLOAD_TOKEN_TTL: int = Field(default=60)

    # --- Backpressure и надёжность ---
    # Раздельные лимиты на конвертацию по виду медиа: видео (ffmpeg,
    # секунды-минуты) не должно занимать все слоты и блокировать быстрые
    # фото —/. `MEDIA_TASK_CONCURRENCY`
    # остаётся общим лимитом для лёгких операций (preview_add/thumb_replace/
    # delete), которым раздельные пулы не нужны.
    MEDIA_TASK_CONCURRENCY: int = Field(default=4)
    MEDIA_TASK_CONCURRENCY_IMAGE: int = Field(default=3)
    MEDIA_TASK_CONCURRENCY_VIDEO: int = Field(default=1)
    MEDIA_TASK_MAX_ATTEMPTS: int = Field(default=5)
    MEDIA_MAX_PREVIEWS: int = Field(default=20)
    MEDIA_TASK_DLQ: str = Field(default="media:tasks:dead")
    # Reclaim зависших PEL-записей media:tasks: раньше
    # при крахе процесса посреди задачи сообщение навсегда оставалось
    # "pending" — никто не подхватывал его повторно. Раз в
    # MEDIA_RECLAIM_INTERVAL_SEC подхватываем записи, провисевшие без ack
    # дольше MEDIA_RECLAIM_MIN_IDLE_MS.
    MEDIA_RECLAIM_INTERVAL_SEC: int = Field(default=30)
    MEDIA_RECLAIM_MIN_IDLE_MS: int = Field(default=60_000)
    # Лок "op+token сейчас в обработке" (media:joblock:*): без него долгая
    # конвертация видео, не успевшая ack за MEDIA_RECLAIM_MIN_IDLE_MS, была бы
    # reclaim'нута и обработана ПОВТОРНО конкурентно с ещё живым оригиналом —
    # см. worker.py::_process_one. TTL должен быть заметно больше самой долгой
    # ожидаемой конвертации (не самого reclaim-интервала).
    MEDIA_JOB_LOCK_TTL_SEC: int = Field(default=1800)
    MEDIA_CONVERT_TIMEOUT_SEC: float = Field(default=1800.0)

    # --- OpenAPI ---
    MEDIA_DOCS_ENABLED: bool = Field(default=True)

    # --- Хранилище ---
    STORAGE_BACKEND: str = Field(default="fs")
    S3_ENDPOINT: str | None = Field(default=None)
    S3_BUCKET: str | None = Field(default=None)
    S3_REGION: str | None = Field(default=None)
    S3_KEY: str | None = Field(default=None)
    S3_SECRET: str | None = Field(default=None)
    S3_SECRET_FILE: str | None = Field(default=None)

    # --- Роли ---
    ROLE_BANNED: str = Field(default="banned")

    # Разрешённые CORS origin'ы (CSV; общее имя переменной с billing —
    # значение можно переопределить отдельно, если mediaworker живёт на
    # другом наборе доменов). Пусто -> CORSMiddleware не подключается.
    CORS_ORIGINS: str = Field(default="")
    PUBLIC_URL: str | None = Field(default=None)
    MEDIA_PUBLIC_URL: str | None = Field(default=None)
    DOMAIN: str = Field(default="")
    MEDIA_DOMAIN: str = Field(default="")

    # Реверс-прокси (Caddy/nginx), которым доверяем X-Forwarded-For/-Proto
    # (CSV IP/CIDR; общее имя переменной с billing). Пусто -> заголовок
    # игнорируется, единственный источник IP клиента — TCP-peer.
    TRUSTED_PROXIES: str = Field(default="")

    # --- Наблюдаемость: метрики Prometheus (/metrics) и трейсинг OpenTelemetry ---
    # Имена переменных совпадают с billing-конфигом (общий .env на весь стек).
    METRICS_ENABLED: bool = Field(default=True)
    METRICS_TOKEN: str | None = Field(default=None)
    METRICS_RATE_LIMIT_MAX: int = Field(default=120)
    METRICS_RATE_LIMIT_WINDOW: int = Field(default=60)
    OTEL_ENABLED: bool = Field(default=False)
    OTEL_EXPORTER_OTLP_ENDPOINT: str | None = Field(default=None)
    OTEL_EXPORTER_OTLP_PROTOCOL: str = Field(default="grpc")
    OTEL_EXPORTER_OTLP_INSECURE: bool = Field(default=True)
    OTEL_SERVICE_NAME: str | None = Field(default=None)

    model_config = SettingsConfigDict(
        env_file=(".env", ".env.dev"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def _resolve_defaults(self) -> "Config":
        """Достроить пути из DATA_DIR, если не заданы явно."""
        if not self.JWT_PUBLIC_KEY_FILE:
            self.JWT_PUBLIC_KEY_FILE = str(Path(self.DATA_DIR) / "keys" / "jwt_public.pem")
        if not self.JWT_KID_FILE:
            self.JWT_KID_FILE = str(Path(self.DATA_DIR) / "keys" / "jwt_kid.txt")
        if not self.JWT_PUBLIC_KEY_PREV_FILE:
            self.JWT_PUBLIC_KEY_PREV_FILE = str(
                Path(self.DATA_DIR) / "keys" / "jwt_public_prev.pem"
            )
        if not self.JWT_KID_PREV_FILE:
            self.JWT_KID_PREV_FILE = str(Path(self.DATA_DIR) / "keys" / "jwt_kid_prev.txt")
        return self

    @model_validator(mode="after")
    def _validate_cors(self) -> "Config":
        """Отклонить ``CORS_ORIGINS=*`` — недопустим вместе с ``allow_credentials=True``
        (всегда включён в ``app.py`` при подключении CORSMiddleware).
        """
        origins = [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
        if "*" in origins:
            raise ValueError(
                "CORS_ORIGINS=* недопустим вместе с allow_credentials=True "
                "(всегда включён) — укажите конкретные origin'ы"
            )
        return self

    # ------------------------------------------------------------------    # Вычисляемые свойства (совпадают с атрибутами старого Config).    # ------------------------------------------------------------------
    @property
    def valkey_url(self) -> str:
        return f"redis://{self.VALKEY_HOST}:{self.VALKEY_PORT}/{self.VALKEY_DB}"

    @property
    def db_dsn(self) -> str:
        """DSN для asyncpg."""
        if self.DB_DSN:
            return self.DB_DSN
        return (
            f"postgresql://{self.DB_USER}:{self._db_pass()}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
        )

    def _db_pass(self) -> str:
        if self.DB_PASS:
            return self.DB_PASS
        fp = self.DB_PASS_FILE or str(Path(self.DATA_DIR) / "keys" / "db.pass")
        if fp and os.path.exists(fp):
            return Path(fp).read_text(encoding="utf-8").strip()
        return ""

    @property
    def uploads_dir(self) -> str:
        return str(Path(self.DATA_DIR) / "uploads")

    @property
    def media_dir(self) -> str:
        return str(Path(self.DATA_DIR) / "media")

    def _read_or_env(self, env_val: str | None, file_path: str | None) -> str:
        val = ""
        if env_val:
            val = env_val
        elif file_path and os.path.exists(file_path):
            val = Path(file_path).read_text(encoding="utf-8").strip()
        if val and "\\n" in val and "\n" not in val:
            val = val.replace("\\n", "\n")
        return val

    def jwt_public_keys(self) -> dict[str, str]:
        """Key ring для верификации JWT: ``{kid: публичный_ключ_PEM}``.

        Читает файлы заново при каждом вызове (не кэширует при старте) —
        billing может ротировать ключ, пока mediaworker уже запущен, а перечитывать
        файлы дешевле, чем требовать рестарта сервиса при каждой ротации.
        Приватного ключа у mediaworker нет и быть не должно —
        только верификация access-токенов billing.
        """
        keys: dict[str, str] = {}
        kid = self._read_or_env(self.JWT_KID, self.JWT_KID_FILE)
        public = self._read_or_env(self.JWT_PUBLIC_KEY, self.JWT_PUBLIC_KEY_FILE)
        if kid and public:
            keys[kid] = public
        prev_kid = self._read_or_env(self.JWT_KID_PREV, self.JWT_KID_PREV_FILE)
        prev_public = self._read_or_env(self.JWT_PUBLIC_KEY_PREV, self.JWT_PUBLIC_KEY_PREV_FILE)
        if prev_kid and prev_public:
            keys[prev_kid] = prev_public
        return keys

    # --- Алиасы для совместимости с кодом, использующим старые имена ---

    @property
    def task_stream(self) -> str:
        return self.MEDIA_TASK_STREAM

    @property
    def result_stream(self) -> str:
        return self.MEDIA_RESULT_STREAM

    @property
    def group(self) -> str:
        return self.MEDIA_GROUP

    @property
    def consumer(self) -> str:
        return self.MEDIA_CONSUMER

    @property
    def status_ttl(self) -> int:
        return self.MEDIA_STATUS_TTL

    @property
    def ban_seconds(self) -> int:
        return self.MEDIA_BAN_SECONDS

    @property
    def keep_original(self) -> bool:
        return self.MEDIA_KEEP_ORIGINAL

    @property
    def max_bytes(self) -> int:
        return self.MEDIA_MAX_BYTES

    @property
    def small_max_bytes(self) -> int:
        return self.MEDIA_SMALL_MAX_BYTES

    @property
    def uploads_per_hour(self) -> int:
        return self.MEDIA_UPLOADS_PER_HOUR

    @property
    def user_media_limit(self) -> int:
        return self.USER_MEDIA_LIMIT

    @property
    def quota_image_bytes(self) -> int:
        return self.MEDIA_QUOTA_IMAGE_BYTES

    @property
    def quota_video_bytes(self) -> int:
        return self.MEDIA_QUOTA_VIDEO_BYTES

    @property
    def webp_quality(self) -> int:
        return self.MEDIA_WEBP_QUALITY

    @property
    def webm_crf(self) -> int:
        return self.MEDIA_WEBM_CRF

    @property
    def webm_cpu_used(self) -> int:
        return self.MEDIA_WEBM_CPU_USED

    @property
    def thumb_size(self) -> int:
        return self.MEDIA_THUMB_SIZE

    @property
    def thumb_quality(self) -> int:
        return self.MEDIA_THUMB_QUALITY

    @property
    def upload_token_ttl(self) -> int:
        return self.MEDIA_UPLOAD_TOKEN_TTL

    @property
    def task_concurrency(self) -> int:
        return self.MEDIA_TASK_CONCURRENCY

    @property
    def task_concurrency_image(self) -> int:
        return self.MEDIA_TASK_CONCURRENCY_IMAGE

    @property
    def task_concurrency_video(self) -> int:
        return self.MEDIA_TASK_CONCURRENCY_VIDEO

    @property
    def task_max_attempts(self) -> int:
        return self.MEDIA_TASK_MAX_ATTEMPTS

    @property
    def max_previews(self) -> int:
        return self.MEDIA_MAX_PREVIEWS

    @property
    def task_dlq_stream(self) -> str:
        return self.MEDIA_TASK_DLQ

    @property
    def reclaim_interval_sec(self) -> int:
        return self.MEDIA_RECLAIM_INTERVAL_SEC

    @property
    def reclaim_min_idle_ms(self) -> int:
        return self.MEDIA_RECLAIM_MIN_IDLE_MS

    @property
    def job_lock_ttl_sec(self) -> int:
        return self.MEDIA_JOB_LOCK_TTL_SEC

    @property
    def task_stream_maxlen(self) -> int:
        return self.MEDIA_TASK_STREAM_MAXLEN

    @property
    def result_stream_maxlen(self) -> int:
        return self.MEDIA_RESULT_STREAM_MAXLEN

    @property
    def tasklog_maxlen(self) -> int:
        return self.MEDIA_TASKLOG_MAXLEN

    @property
    def tasklog_ttl(self) -> int:
        return self.MEDIA_TASKLOG_TTL

    @property
    def proclog_max_jobs(self) -> int:
        return self.MEDIA_PROCLOG_MAX_JOBS

    @property
    def proclog_ttl(self) -> int:
        return self.MEDIA_PROCLOG_TTL

    @property
    def metrics_interval_sec(self) -> int:
        return self.MEDIA_METRICS_INTERVAL_SEC

    @property
    def metrics_ttl_sec(self) -> int:
        return self.MEDIA_METRICS_TTL_SEC

    @property
    def backend(self) -> str:
        return self.STORAGE_BACKEND.lower()

    @property
    def role_banned(self) -> str:
        return self.ROLE_BANNED

    @property
    def docs_enabled(self) -> bool:
        return self.MEDIA_DOCS_ENABLED

    @property
    def cors_origins_list(self) -> list[str]:
        """`CORS_ORIGINS` как список непустых origin'ов (CSV → list)."""
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def trusted_proxies_list(self) -> list[str]:
        """`TRUSTED_PROXIES` как список непустых IP/CIDR (CSV → list)."""
        return [p.strip() for p in self.TRUSTED_PROXIES.split(",") if p.strip()]

    @property
    def jwt_alg(self) -> str:
        return self.JWT_ALG

    @property
    def jwt_iss(self) -> str:
        return self.JWT_ISS

    @property
    def s3_endpoint(self) -> str | None:
        return self.S3_ENDPOINT

    @property
    def s3_bucket(self) -> str | None:
        return self.S3_BUCKET

    @property
    def s3_region(self) -> str | None:
        return self.S3_REGION

    @property
    def s3_key(self) -> str | None:
        return self.S3_KEY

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
    def convert_timeout_sec(self) -> float:
        return float(self.MEDIA_CONVERT_TIMEOUT_SEC)

    @classmethod
    def load(cls) -> "Config":
        """Обратная совместимость: старый factory-метод."""
        return cls()


__all__ = ["Config"]
