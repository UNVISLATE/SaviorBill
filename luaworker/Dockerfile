FROM alpine:3.20 AS base

# Lua 5.4 + luarocks и тулчейн для сборки C-роков (luasocket/luasec/cjson).
RUN apk add --no-cache \
        lua5.4 lua5.4-dev luarocks5.4 \
        gcc musl-dev make \
        openssl-dev ca-certificates \
    && ln -sf /usr/bin/lua5.4 /usr/bin/lua \
    && luarocks-5.4 install lua-cjson \
    && luarocks-5.4 install luasocket 3.1.0-1 \
    && luarocks-5.4 install luasec 1.3.2-1 \
    && luarocks-5.4 install redis-lua \
    && luarocks-5.4 install luaossl

WORKDIR /app
COPY src/ /app/


# Тесты песочницы гоняются при сборке: падение = образ не собирается
# (тот же приём, что в src/Dockerfile и mediaworker/Dockerfile).
FROM base AS tests

RUN apk add --no-cache openssl python3
COPY tests/ /app/tests/
RUN lua tests/sandbox_test.lua \
    && lua tests/handlers_test.lua \
    && lua tests/httpc_test.lua \
    && lua tests/httpc_tls_test.lua \
    && touch /app/.tests-passed


FROM base AS runtime

LABEL saviorbill.abi="alpine-3.20-musl-lua54"

COPY --from=tests /app/.tests-passed /app/.tests-passed

# /app/data монтируется read-only (см. deploy/docker-compose.yml) — chown не
# нужен, непривилегированному пользователю достаточно обычных прав чтения.
RUN addgroup -S -g 10001 app && adduser -S -u 10001 -G app app \
    && chown -R app:app /app
USER app

ENV VALKEY_HOST=valkey \
    VALKEY_PORT=6379 \
    VALKEY_DB=0 \
    LUA_TASK_STREAM=lua:tasks \
    LUA_RESP_KEY_PREFIX=lua:resp: \
    LUA_RESP_KEY_TTL_SEC=300 \
    LUA_GROUP=luaworkers \
    LUA_MEMORY_WARN_MB=64 \
    LUA_CHUNK_CACHE_SIZE=64 \
    LUA_CACHE_TIMEOUT_SEC=2 \
    BILLING_URL=http://billing:8000 \
    LUA_HTTP_CAFILE=/etc/ssl/certs/ca-certificates.crt \
    LUA_HTTP_TLS_VERIFY=1

CMD ["lua", "main.lua"]