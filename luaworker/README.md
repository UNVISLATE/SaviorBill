# LuaWorker

Изолированный исполнитель Lua-задач для SaviorBill. Запускается **отдельным
контейнером** и общается с ядром через **Redis Streams (Valkey)**.

## Зачем
Согласно архитектуре Lua — это «движок интеграций»: платёжные
системы, вебхуки, внешние API. Логика обновляется без пересборки Python-ядра —
достаточно поменять Lua-задачу/обработчик.

Контракт интеграционных скриптов и правила для их написания находятся в
[`docs/lua/`](../docs/lua/README.md). Этот README описывает именно runtime и
шину LuaWorker.

## Как работает шина
```
Python (LuaBus.call)                              LuaWorker
   |  XADD lua:tasks cid/kind/payload/resp_key/deadline_ms/memory_warn_mb |
   | -------------------------------------------------------------> | XREADGROUP (BLOCK)
   |                                                                | handlers.dispatch(kind, payload, meta)
   |  RPUSH lua:resp:{cid} + EXPIRE                                 |
   | <------------------------------------------------------------- | XACK lua:tasks
   |  BLPOP lua:resp:{cid}                                          |
```

- Корреляция запрос/ответ — по полю `cid`; единственный канал ответа —
  персональный список `lua:resp:{cid}` с TTL (`LUA_RESP_KEY_TTL_SEC`).
  Общий стрим `lua:results` удалён полностью.
- Перед выполнением и во время него проверяется `deadline_ms` (из подписанной
  задачи): до старта, в debug-хуке (wall-clock), в HTTP (timeout ограничен
  остатком дедлайна) и в cache-операциях. При истечении задача прерывается,
  lock снимается, выполняется XACK, ошибка таймаута возвращается в `resp_key`.
- Задачи читаются consumer-группой `LUA_GROUP` (горизонтально масштабируется:
  поднимите несколько реплик с разными `LUA_CONSUMER`). Для rolling upgrade
  обновляйте LuaWorker и billing вместе: старый worker без `resp_key` не
  совместим с новым billing, а новый worker не отвечает в общий стрим.

## Виды задач (`kind`)
| kind      | payload                                   | назначение                          |
|-----------|-------------------------------------------|-------------------------------------|
| `eval`    | `{ code, data }`                          | исполнить Lua-код в песочнице        |
| `http`    | `{ url, method?, headers?, body? }`       | внешний HTTP-запрос (интеграции)     |
| `billing` | `{ cmd, args }`                           | команда ядру биллинга (внутр. API)   |
| `run_script` | `{ script, kind?, ctx }`               | загрузить и выполнить `handle(ctx)`  |

Новый вид задачи — это новая функция в `luaworker/src/handlers.lua`.

### Песочница `run_script`
Скриптам (service/payment/trigger) доступны, помимо `json`/`http`/`billing`:

- `log(...)`, `log.info/warn/error(...)` — лог выполнения; записи возвращаются в
  результате (`logs`) и при успехе, и при ошибке/таймауте, сохраняются в Valkey
  ключом `LUA_LOG_PREFIX..cid` с TTL `LUA_LOG_TTL` (по умолчанию 3600 с) и
  архивируются billing в `task_archive.logs`;
- `crypto` — `sha1/sha256/sha512/md5`, `hmac_sha256/hmac_sha512`,
  `base64_encode/base64_decode`, `hex` (поверх OpenSSL/luaossl);
- `cache` — `get/set(key,val,ttl?)/del/incr` поверх Valkey (префикс
  `LUA_CACHE_PREFIX`); соединение ограничено `LUA_CACHE_TIMEOUT_SEC` (2 с по
  умолчанию) и остатком дедлайна и закрывается после выполнения (включая ошибку);
- скомпилированный чанк скрипта кэшируется по sha256 (`LUA_CHUNK_CACHE_SIZE`,
  64 по умолчанию), но каждый запуск получает новый sandbox с подменённым
  `_ENV` — глобальные/локальные состояния между задачами не разделяются;
- при превышении `memory_warn_mb` (из задачи / `LUA_MEMORY_WARN_MB`, дефолт
  64 МБ) или ошибке скрипта формируется диагностический дамп формата A
  (traceback/кадры стека, пик памяти, инструкции, время, логи, безопасный ctx
  с маскировкой секретов, ошибка); billing сохраняет его в
  `PRIVATE_DATA_DIR/lua_diagnostics`, метаданные — в `lua_diagnostics`, retention
  `lua.diagnostics_retention_days` (7 дней по умолчанию).

## Переменные окружения
`VALKEY_HOST/PORT/DB`, `LUA_TASK_STREAM`, `LUA_GROUP`, `LUA_CONSUMER`,
`BILLING_URL`, `LUA_SERVICE_TOKEN` (сервисный токен для команд биллинга),
`LUA_LOG_TTL`, `LUA_LOG_PREFIX`, `LUA_CACHE_PREFIX`, `LUA_CACHE_TIMEOUT_SEC`,
`LUA_CHUNK_CACHE_SIZE`, `LUA_MEMORY_WARN_MB`, `LUA_RESP_KEY_PREFIX`,
`LUA_RESP_KEY_TTL_SEC`, `LUA_MAX_INSTRUCTIONS`, `LUA_MAX_STRING_BYTES`.

### HTTPS и проверка TLS

Все HTTPS-запросы — и внешние `http.request`, и служебные внутренние — по
умолчанию проверяют цепочку сертификата через OpenSSL и имя хоста. Имя хоста
сверяется после TLS-handshake, но **до отправки HTTP-запроса**. Для DNS и IP
используются соответствующие SAN; wildcard разрешён только как полная левая
метка (`*.example.com`). CN используется как legacy-fallback для DNS только при
отсутствии DNS SAN; для IP-адреса обязателен IP SAN.

- `LUA_HTTP_CAFILE` — PEM-файл доверенных CA, по умолчанию
  `/etc/ssl/certs/ca-certificates.crt`. Для приватного CA смонтируйте его в
  контейнер и задайте этот путь. Свой файл заменяет системный bundle, поэтому
  при одновременных публичных запросах включите в него и публичные корни.
  Недоступный или некорректный CA-файл приводит к ошибке запроса (fail closed),
  а не к незаметному отключению проверки.
- `LUA_HTTP_TLS_VERIFY=1` — безопасное значение по умолчанию. Только точное
  значение `0` отключает проверку цепочки и имени хоста для локальной отладки;
  при этом в stderr выводится предупреждение. Любые другие значения сохраняют
  проверку. Параметров отключения TLS у отдельного Lua-скрипта/запроса нет.

LuaSec закреплён на версии 1.3.2: коннектор использует его API `https.tcp` и
структуру SAN/CN сертификата. Обычные HTTP-запросы TLS-настройки не затрагивают.

## Пример использования LuaBus в Python-коде биллинга
```python
from lua.deps import get_lua_bus_configured

bus = get_lua_bus_configured(request)
res = await bus.call("http", {"url": "https://api.example.com/ping"})
res = await bus.call("eval", {"code": "return data.x + data.y", "data": {"x": 2, "y": 3}})
```
