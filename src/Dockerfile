# syntax=docker/dockerfile:1
#
#   base    — прод-зависимости + исходники (общий слой).
#   tests   — добавляет dev-зависимости и ГОНЯЕТ юнит-тесты прямо во время сборки.
#             Если хоть один юнит-тест падает — стадия (и весь образ) не собирается.
#   runtime — финальный образ для прода: БЕЗ тестов и dev-зависимостей.

FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src

WORKDIR /app

# Прод-зависимости отдельным слоем для кэширования.
COPY src/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ /app/src/
COPY alembic.ini /app/alembic.ini
COPY migrations/ /app/migrations/
# Версия приложения (см. utils/version.py): по умолчанию — committed
# заглушка "0.0.0-dev"; CI перезаписывает файл вычисленной через
# setuptools_scm версией непосредственно перед `docker build` релиза
COPY VERSION /app/VERSION


FROM base AS tests

COPY src/requirements-dev.txt /app/requirements-dev.txt
RUN pip install --no-cache-dir -r requirements-dev.txt

COPY deploy/test/pytest.ini /app/pytest.ini
COPY tests/ /app/tests/
COPY deploy/docker-compose.yml deploy/setup.sh deploy/.env.example /app/deploy/
COPY .dockerignore /app/.dockerignore

ENV DB_PASS=build

# Гоняем ТОЛЬКО юнит-тесты (без внешних сервисов). Падение = сборка падает.
# JWT-ключевую пару (RS256) для тестов conftest.py генерирует сам — ARG/ENV не нужны.
RUN pytest -m unit && touch /app/.unit-tests-passed


FROM base AS runtime

COPY --from=tests /app/.unit-tests-passed /app/.unit-tests-passed

# gosu не нужен: util-linux (setpriv) уже есть в python:3.14-slim-bookworm.
# Это убирает apt-слой из runtime-образа и сетевую зависимость от Debian.
RUN groupadd -r -g 10001 app && useradd -r -u 10001 -g app app \
    && mkdir -p /home/app && chown app:app /home/app \
    && chown -R app:app /app

ENV HOME=/home/app

EXPOSE 8000

COPY src/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh
ENTRYPOINT ["/app/entrypoint.sh"]
