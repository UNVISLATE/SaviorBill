# syntax=docker/dockerfile:1
#
# Многостадийная сборка mediaworker с авто-прогоном юнит-тестов (как у billing).
#
#   base    — ffmpeg + прод-зависимости + исходники.
#   tests   — dev-зависимости + ГОНЯЕТ юнит-тесты во время сборки (падение = провал).
#   runtime — финальный образ без dev-зависимостей и тестов.
#
# runtime копирует «маркер успешных тестов» из стадии tests => обычный build
# обязан пройти тесты.

FROM python:3.12-slim-bookworm AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src

# ffmpeg для конвертации изображений (webp) и видео (webm).
RUN for i in 1 2 3; do \
        apt-get update -o Acquire::http::Timeout=30 -o Acquire::Retries=3 --error-on=any && \
        apt-get install -y --no-install-recommends -o Acquire::http::Timeout=30 -o Acquire::Retries=3 ffmpeg && break; \
        if [ "$i" = "3" ]; then exit 1; fi; \
        sleep 5; \
    done && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ /app/src/
# Версия приложения (см. utils/version.py) — та же схема, что и у billing.
COPY VERSION /app/VERSION


FROM base AS tests

COPY requirements-dev.txt /app/requirements-dev.txt
RUN pip install --no-cache-dir -r requirements-dev.txt

COPY pytest.ini /app/pytest.ini
COPY tests/ /app/tests/

RUN pytest -q && touch /app/.tests-passed


FROM base AS runtime

COPY --from=tests /app/.tests-passed /app/.tests-passed

# gosu — уронить привилегии после chown volume'а data/ (см. entrypoint.sh).
RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -r -g 10001 app && useradd -r -u 10001 -g app app \
    && chown -R app:app /app

ENV VALKEY_HOST=valkey \
    VALKEY_PORT=6379 \
    VALKEY_DB=0 \
    DB_HOST=db \
    DB_PORT=5432 \
    DATA_DIR=/app/data \
    MEDIA_TASK_STREAM=media:tasks \
    MEDIA_RESULT_STREAM=media:results \
    MEDIA_GROUP=mediaworkers \
    STORAGE_BACKEND=fs

EXPOSE 8001

COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh
ENTRYPOINT ["/app/entrypoint.sh"]
