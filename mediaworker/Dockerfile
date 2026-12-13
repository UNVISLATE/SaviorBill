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

FROM mwader/static-ffmpeg:7.1@sha256:a8090df5f5608daef387e1b2e93b98aaacb4d92153ad904e7d715c725724fca4 AS ffmpeg

FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src

# ffmpeg/ffprobe — статические сборки. Это убирает apt-зависимость от
# 190+ пакетов Debian и не ломается на медленном/частичном apt-индексе.
COPY --from=ffmpeg /ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg /ffprobe /usr/local/bin/ffprobe
RUN chmod 0755 /usr/local/bin/ffmpeg /usr/local/bin/ffprobe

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

# gosu не нужен: util-linux (setpriv) уже есть в python:3.14-slim-bookworm.
RUN groupadd -r -g 10001 app && useradd -r -u 10001 -g app app \
    && mkdir -p /home/app && chown app:app /home/app \
    && chown -R app:app /app

ENV HOME=/home/app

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
