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
Python (LuaBus.call)                    LuaWorker
   |  XADD lua:tasks  cid/kind/payload/resp_key |
   | -------------------------------------------> | XREADGROUP (BLOCK 0)
   |                                              | handlers.dispatch(kind, payload)
   |  RPUSH lua:resp:{cid} + XADD lua:results      |
   | <------------------------------------------- | XACK lua:tasks
   |  BLPOP lua:resp:{cid}                        |
```

- Корреляция запрос/ответ — по полю `cid`; основной канал — персональный
  ключ `lua:resp:{cid}` с TTL. Ответ также дублируется в `lua:results` для
  совместимости со старым billing/наблюдаемостью.
- Задачи читаются consumer-группой `LUA_GROUP` (горизонтально масштабируется:
  поднимите несколько реплик с разными `LUA_CONSUMER`).
- При rolling upgrade сначала обновляйте LuaWorker (он dual-write в
  `lua:results`), затем billing: новый billing ждёт `resp_key` и не совместим
  со старым worker без этого поля.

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
  результате (`logs`) и сохраняются в Valkey ключом `LUA_LOG_PREFIX..cid` с TTL
  `LUA_LOG_TTL` (по умолчанию 3600 с);
- `crypto` — `sha1/sha256/sha512/md5`, `hmac_sha256/hmac_sha512`,
  `base64_encode/base64_decode`, `hex` (поверх OpenSSL/luaossl);
- `cache` — `get/set(key,val,ttl?)/del/incr` поверх Valkey (префикс
  `LUA_CACHE_PREFIX`).

## Переменные окружения
`VALKEY_HOST/PORT/DB`, `LUA_TASK_STREAM`, `LUA_RESP_STREAM`, `LUA_GROUP`,
`LUA_CONSUMER`, `BILLING_URL`, `LUA_SERVICE_TOKEN` (сервисный токен для команд
биллинга), `LUA_LOG_TTL`, `LUA_LOG_PREFIX`, `LUA_CACHE_PREFIX`.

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
