-- LuaWorker: исполнитель Lua-задач из шины Redis Streams (Valkey).
--
-- Поток работы:
--   1. Биллинг публикует задачу в LUA_TASK_STREAM (XADD) с полями cid/kind/payload/resp_key/deadline_ms.
--   2. Воркер читает её через consumer-группу (XREADGROUP), исполняет handler.
--   3. Результат кладётся в персональный список lua:resp:{cid} (RPUSH + EXPIRE).
--   4. Задача подтверждается (XACK).
--
-- Если задан BUS_SIGNING_KEY (общий с billing) — задачи/результаты подписываются
-- HMAC-SHA256 (поля ts+sig, см. verify_signed/sign_fields выше), что закрывает
-- подделку сообщений тем, у кого есть прямой доступ к Valkey.

local redis = require("redis")
local cjson = require("cjson")
local socket = require("socket")
local handlers = require("handlers")
local sbox = require("sbox")

local function env(key, default)
  local v = os.getenv(key)
  if v == nil or v == "" then
    return default
  end
  return v
end

local HOST = env("VALKEY_HOST", "valkey")
local PORT = tonumber(env("VALKEY_PORT", "6379"))
local DB = tonumber(env("VALKEY_DB", "0"))
local TASK = env("LUA_TASK_STREAM", "lua:tasks")
local GROUP = env("LUA_GROUP", "luaworkers")
-- Уникальное имя консьюмера на реплику: HOSTNAME (id контейнера) + случайный
-- суффикс. Иначе несколько реплик с одинаковым именем делят PEL и путают
-- атрибуцию pending-задач при масштабировании.
math.randomseed(math.floor(socket.gettime() * 1000))
local DEFAULT_CONSUMER = (env("HOSTNAME", "worker") .. "-" .. tostring(math.random(100000, 999999)))
local CONSUMER = env("LUA_CONSUMER", DEFAULT_CONSUMER)
local LOG_TTL = tonumber(env("LUA_LOG_TTL", "3600"))
local LOG_PREFIX = env("LUA_LOG_PREFIX", "lua:log:")
-- HMAC-ключ подписи lua:tasks — общий с
-- billing. Пустой = подпись отключена (dev-режим, совпадает с Python-стороной).
local SIGNING_KEY = env("BUS_SIGNING_KEY", "")
-- Окно допустимого расхождения времени (anti-replay), см. security/sec/bus_sign.py.
-- Задачи могут ждать в backlog дольше 5 минут, поэтому окно freshness для
-- потоков совпадает с допустимым временем ожидания в очереди.
local MAX_SKEW_SEC = tonumber(env("BUS_SIGN_MAX_SKEW_SEC", "86400"))
local DEFAULT_MEMORY_WARN_MB = tonumber(env("LUA_MEMORY_WARN_MB", "64")) or 64
-- Персональный ключ ответа (lua:resp:{cid}); TTL должен пережить timeout
-- billing-вызова, но не копиться после падения caller'а.
local RESP_KEY_PREFIX = env("LUA_RESP_KEY_PREFIX", "lua:resp:")
local RESP_KEY_TTL = tonumber(env("LUA_RESP_KEY_TTL_SEC", "300"))
-- Reclaim зависших задач: раз в LUA_RECLAIM_INTERVAL_SEC
-- проверяем через XPENDING записи, которые провисели в PEL дольше
-- LUA_RECLAIM_MIN_IDLE_MS без ack (например, консьюмер упал после XREADGROUP,
-- но до XACK), забираем их себе через XCLAIM и исполняем как обычные задачи.
local RECLAIM_INTERVAL_SEC = tonumber(env("LUA_RECLAIM_INTERVAL_SEC", "30"))
local RECLAIM_MIN_IDLE_MS = tonumber(env("LUA_RECLAIM_MIN_IDLE_MS", "60000"))
-- Пока handler жив, reclaim не должен забирать его запись. TTL с запасом
-- покрывает несколько последовательных HTTP-вызовов скрипта.
local TASK_LOCK_TTL_SEC = tonumber(env("LUA_TASK_LOCK_TTL_SEC", "1800"))
-- Лимит попыток исполнения одной задачи (используем родной delivery-count
-- Redis Streams из XPENDING, отдельный счётчик не нужен) — при превышении
-- задача не reclaim-ится повторно, а сразу считается провалившейся.
local MAX_ATTEMPTS = tonumber(env("LUA_TASK_MAX_ATTEMPTS", "5"))
-- Метрики воркера (счётчики + CPU%/RSS + last_seen) периодически пушатся в
-- Valkey-хэш lua:metrics:{CONSUMER} — billing переэкспортирует счётчики как
-- Prometheus Gauge и агрегирует весь хэш в мониторинге инстансов (см.
-- telemetry/instance_metrics.py). Push, а не pull — у воркера нет своего
-- HTTP-порта для /metrics, и это не нужно вводить только под один эндпоинт.
local METRICS_INTERVAL_SEC = tonumber(env("LUA_METRICS_INTERVAL_SEC", "15"))
local METRICS_PREFIX = env("LUA_METRICS_PREFIX", "lua:metrics:")
-- TTL хэша метрик — больше интервала пуша, чтобы billing не считал воркер
-- живым дольше, чем на самом деле (умерший процесс просто не продлит TTL).
local METRICS_TTL_SEC = tonumber(env("LUA_METRICS_TTL_SEC", "60"))

-- redis-lua не знает stream-команды из коробки — регистрируем их.
for _, cmd in ipairs({ "xack", "xgroup", "xreadgroup", "xclaim", "xpending", "xrange", "hset", "expire", "rpush" }) do
  redis.commands[cmd] = redis.command(cmd:upper())
end

-- Накопленные с момента старта процесса счётчики (сбрасываются в 0 при
-- рестарте воркера — это ожидаемо и видно в Grafana как обрыв графика, а не
-- ошибка сбора метрик).
local metrics = { processed_total = 0, errors_total = 0, reclaimed_total = 0, exec_ms_sum = 0 }
local last_metrics_push = 0

-- Раз в METRICS_INTERVAL_SEC отправить снимок счётчиков в Valkey.
-- Читает /proc/self/status (VmRSS) и дельту /proc/self/stat (utime+stime)
-- между тиками для cpu_percent — без внешних Lua-зависимостей (аналога
-- psutil для Lua нет, а парсить /proc дешевле и надёжнее, чем вывод top/ps).
local last_cpu_ticks = nil
local last_cpu_wall = nil
local CLK_TCK = 100 -- почти всегда 100 на Linux (getconf CLK_TCK); без libc-байндинга не вычислить точнее

local function read_rss_mb()
  local f = io.open("/proc/self/status", "r")
  if not f then
    return 0
  end
  local rss_kb = 0
  for line in f:lines() do
    local kb = line:match("^VmRSS:%s+(%d+)%s+kB")
    if kb then
      rss_kb = tonumber(kb)
      break
    end
  end
  f:close()
  return rss_kb / 1024
end

local function read_cpu_ticks()
  local f = io.open("/proc/self/stat", "r")
  if not f then
    return nil
  end
  local line = f:read("*l")
  f:close()
  -- Поля после закрывающей ')' имени процесса (может содержать пробелы) —
  -- в этом хвосте utime/stime — 12-е/13-е поля (полные поля 14/15 из
  -- proc(5), минус pid+comm, которые сюда не входят).
  local tail = line:match("%)%s*(.*)$")
  if not tail then
    return nil
  end
  local fields = {}
  for tok in tail:gmatch("%S+") do
    fields[#fields + 1] = tok
  end
  local utime, stime = tonumber(fields[12]), tonumber(fields[13])
  if not utime or not stime then
    return nil
  end
  return utime + stime
end

-- cpu_percent = (дельта тиков CPU / дельта тиков CLK_TCK) * 100, за период
-- между двумя пушами метрик — не за всё время жизни процесса.
local function read_cpu_percent()
  local ticks = read_cpu_ticks()
  local now = socket.gettime()
  if not ticks then
    return 0
  end
  local percent = 0
  if last_cpu_ticks and last_cpu_wall then
    local dt_wall = now - last_cpu_wall
    local dt_ticks = ticks - last_cpu_ticks
    if dt_wall > 0 then
      percent = (dt_ticks / CLK_TCK) / dt_wall * 100
    end
  end
  last_cpu_ticks, last_cpu_wall = ticks, now
  return percent
end

local PROCESS_STARTED_AT = os.time()

local function maybe_push_metrics(client)
  local now = socket.gettime()
  if now - last_metrics_push < METRICS_INTERVAL_SEC then
    return
  end
  last_metrics_push = now
  local avg_exec_ms = 0
  if metrics.processed_total > 0 then
    avg_exec_ms = metrics.exec_ms_sum / metrics.processed_total
  end
  local key = METRICS_PREFIX .. CONSUMER
  pcall(function()
    client:hset(
      key,
      "service", "lua",
      "consumer", CONSUMER,
      "started_at", tostring(PROCESS_STARTED_AT),
      "processed_total", tostring(metrics.processed_total),
      "errors_total", tostring(metrics.errors_total),
      "reclaimed_total", tostring(metrics.reclaimed_total),
      "avg_exec_ms", string.format("%.2f", avg_exec_ms),
      "cpu_percent", string.format("%.2f", read_cpu_percent()),
      "rss_mb", string.format("%.2f", read_rss_mb()),
      "last_seen_at", tostring(os.time())
    )
    client:expire(key, METRICS_TTL_SEC)
  end)
end

-- Сравнение строк за постоянное время (не выдаёт длину общего префикса через
-- время выполнения) — используется для сверки HMAC-подписи.
local function ct_equal(a, b)
  if type(a) ~= "string" or type(b) ~= "string" or #a ~= #b then
    return false
  end
  local diff = 0
  for i = 1, #a do
    diff = diff | (string.byte(a, i) ~ string.byte(b, i))
  end
  return diff == 0
end

-- Каноническая строка полей сообщения (без sig), отсортированных по имени —
-- должна побайтово совпадать с `security/sec/bus_sign.py::_canonical`.
local function canonical_fields(map)
  local keys = {}
  for k in pairs(map) do
    if k ~= "sig" then
      keys[#keys + 1] = k
    end
  end
  table.sort(keys)
  local parts = {}
  for _, k in ipairs(keys) do
    parts[#parts + 1] = k .. "=" .. tostring(map[k])
  end
  return table.concat(parts, "\31")
end

-- Проверить подпись+окно времени входящего сообщения. `true`, если подпись
-- отключена (SIGNING_KEY пуст) — совпадает с поведением Python-стороны.
local function verify_signed(map)
  if SIGNING_KEY == "" then
    return true
  end
  local sig, ts = map.sig, map.ts
  if not sig or not ts then
    return false
  end
  local ts_num = tonumber(ts)
  if not ts_num then
    return false
  end
  local skew = math.abs(socket.gettime() - ts_num)
  if skew > MAX_SKEW_SEC then
    return false
  end
  local expected = sbox.hmac_sha256_hex(SIGNING_KEY, canonical_fields(map))
  return ct_equal(expected, sig)
end

-- Подписать исходящее сообщение (добавить ts+sig) либо вернуть без изменений,
-- если подпись отключена — совпадает с `security/sec/bus_sign.py::sign_fields`.
local function sign_fields(map)
  if SIGNING_KEY == "" then
    return map
  end
  map.ts = tostring(math.floor(socket.gettime()))
  map.sig = sbox.hmac_sha256_hex(SIGNING_KEY, canonical_fields(map))
  return map
end

local function connect()
  local client = redis.connect(HOST, PORT)
  if DB and DB > 0 then
    client:select(DB)
  end
  -- Создаём consumer-группу (идемпотентно). Стартуем с "0", а не "$", чтобы не
  -- потерять задачи, добавленные в стрим до момента создания группы (cold-start
  -- гонка между продюсером-биллингом и воркером на свежем стеке).
  local ok, err = pcall(function()
    client:xgroup("CREATE", TASK, GROUP, "0", "MKSTREAM")
  end)
  if not ok and not tostring(err):find("BUSYGROUP") then
    error(err)
  end
  return client
end

-- Преобразовать плоский список [k1, v1, k2, v2, ...] в таблицу.
local function fields_to_map(fields)
  local map = {}
  for i = 1, #fields, 2 do
    map[fields[i]] = fields[i + 1]
  end
  return map
end

-- Развернуть таблицу field->value в плоский список для клиента redis-lua.
local function map_to_args(map)
  local args = {}
  for k, v in pairs(map) do
    args[#args + 1] = k
    args[#args + 1] = v
  end
  return args
end

local function safe_resp_key(raw)
  if type(raw) ~= "string" or raw == "" then
    return ""
  end
  if raw:sub(1, #RESP_KEY_PREFIX) ~= RESP_KEY_PREFIX then
    return ""
  end
  if #raw > 256 then
    return ""
  end
  return raw
end

-- Публикует подписанный ответ в персональный список lua:resp:{cid} с TTL.
-- Общего стрима lua:results больше нет: без валидного resp_key отвечать некуда.
local function emit_response(client, fields, resp_key)
  local resp = sign_fields(fields)
  local key = safe_resp_key(resp_key)
  if key ~= "" then
    pcall(function()
      client:rpush(key, cjson.encode(resp))
      client:expire(key, RESP_KEY_TTL)
    end)
  end
end

local function error_payload(message, extra)
  local out = {
    error = tostring(message or "luaworker error"),
    retryable = (type(extra) == "table" and extra.retryable == true) or false,
  }
  if type(extra) == "table" then
    if extra.reason then out.reason = extra.reason end
    if extra.logs then out.logs = extra.logs end
    if extra.diagnostics then out.diagnostics = extra.diagnostics end
  end
  return out
end

local function handle(client, entry_id, map)
  local cid = map.cid or ""
  local traceparent = map.traceparent

  local ok_sig, sig_valid = pcall(verify_signed, map)
  if not ok_sig or not sig_valid then
    -- Задача с неверной/отсутствующей подписью — не исполняем, сразу ack
    -- (не через reclaim — иначе честно повторяли бы заведомо поддельное
    -- сообщение бесконечно).
    metrics.errors_total = metrics.errors_total + 1
    io.stderr:write("[luaworker] rejected task cid=" .. cid .. ": invalid signature\n")
    client:xack(TASK, GROUP, entry_id)
    return
  end

  local resp_key = map.resp_key or ""

  local lock_key = "lua:task:lock:" .. entry_id
  local locked = client:set(lock_key, CONSUMER, "NX", "EX", TASK_LOCK_TTL_SEC)
  if not locked then
    -- Другой consumer уже исполняет эту запись; не дублируем side effects.
    io.stderr:write("[luaworker] task " .. entry_id .. " already in flight\n")
    return
  end

  local deadline_sec = tonumber(map.deadline_ms)
  if deadline_sec then
    deadline_sec = deadline_sec / 1000
  end
  local t0 = socket.gettime()
  local ok = true
  local result
  if deadline_sec and t0 >= deadline_sec then
    -- Дедлайн истёк ещё до старта: не исполняем скрипт, сразу отвечаем ошибкой.
    result = {
      __error = true,
      error = "luaworker timeout: deadline exceeded before execution",
      reason = "timeout",
      retryable = false,
      logs = {},
    }
  else
    local ok_dec, payload_tbl = pcall(cjson.decode, map.payload or "{}")
    if not ok_dec then
      result = {
        __error = true,
        error = "invalid json payload: " .. tostring(payload_tbl),
        retryable = false,
        logs = {},
      }
    else
      sbox.set_deadline(deadline_sec)
      sbox.set_memory_limit_mb(tonumber(map.memory_warn_mb) or DEFAULT_MEMORY_WARN_MB)
      sbox.clear_failure()
      ok, result = pcall(handlers.dispatch, map.kind, payload_tbl, { cid = cid })
      sbox.set_deadline(nil)
      sbox.set_memory_limit_mb(nil)
    end
  end

  local elapsed = socket.gettime() - t0
  if deadline_sec and socket.gettime() > deadline_sec then
    if not (type(result) == "table" and result.reason == "timeout") then
      local logs = (type(result) == "table" and result.logs) or {}
      ok = true
      result = {
        __error = true,
        error = "luaworker timeout: deadline exceeded",
        reason = "timeout",
        retryable = false,
        logs = logs,
      }
    end
  end

  metrics.processed_total = metrics.processed_total + 1
  metrics.exec_ms_sum = metrics.exec_ms_sum + elapsed * 1000
  local is_error = (not ok) or (type(result) == "table" and result.__error == true)
  if is_error then
    metrics.errors_total = metrics.errors_total + 1
  end

  local logs = {}
  if type(result) == "table" and type(result.logs) == "table" then
    logs = result.logs
  end
  -- Логи сохраняем и при успехе, и при ошибке/таймауте.
  if cid ~= "" and LOG_TTL and LOG_TTL > 0 then
    pcall(function()
      client:set(LOG_PREFIX .. cid, cjson.encode(logs), "EX", LOG_TTL)
    end)
  end

  if not is_error then
    emit_response(
      client,
      { cid = cid, ok = "1", data = cjson.encode(result), traceparent = traceparent },
      resp_key
    )
  else
    local payload
    if not ok then
      if type(result) == "table" then
        payload = error_payload(result.error or result, {
          retryable = result.retryable,
          reason = result.reason,
          logs = logs,
          diagnostics = result.diagnostics,
        })
      else
        payload = error_payload(result, { logs = logs })
      end
    else
      payload = error_payload(result.error, {
        retryable = result.retryable,
        reason = result.reason,
        logs = logs,
        diagnostics = result.diagnostics,
      })
    end
    emit_response(
      client,
      { cid = cid, ok = "0", data = cjson.encode(payload), traceparent = traceparent },
      resp_key
    )
  end

  client:xack(TASK, GROUP, entry_id)
  client:del(lock_key)
end

-- Раз в RECLAIM_INTERVAL_SEC подхватить зависшие записи PEL: консьюмер мог
-- упасть между XREADGROUP и XACK — сообщение осталось
-- "pending" навсегда без reclaim. Лимит попыток — родной delivery-count из
-- XPENDING, при превышении задача не забирается повторно, а сразу считается
-- провалившейся (ack + failed-результат с причиной max_retries_exceeded).
local function reclaim_once(client)
  local ok, pending = pcall(function()
    return client:xpending(TASK, GROUP, "IDLE", RECLAIM_MIN_IDLE_MS, "-", "+", 50)
  end)
  if not ok or not pending then
    return
  end
  for _, item in ipairs(pending) do
    local id, delivery_count = item[1], tonumber(item[4])
    local lock_key = "lua:task:lock:" .. id
    local live = client:get(lock_key)
    if live then
      -- Запись всё ещё исполняется живым consumer'ом.
    elseif delivery_count and delivery_count > MAX_ATTEMPTS then
      -- Лимит попыток исчерпан — забираем cid для отчёта, ack без reclaim.
      local cid = ""
      local resp_key = ""
      local ok_r, rows = pcall(function() return client:xrange(TASK, id, id) end)
      if ok_r and rows and rows[1] then
        local task_map = fields_to_map(rows[1][2])
        cid = task_map.cid or ""
        local ok_s, sig_ok = pcall(verify_signed, task_map)
        if ok_s and sig_ok then
          resp_key = task_map.resp_key or ""
        end
      end
      io.stderr:write("[luaworker] task " .. id .. " (cid=" .. cid .. ") exceeded max attempts\n")
      client:xack(TASK, GROUP, id)
      emit_response(client, { cid = cid, ok = "0", data = cjson.encode("max_retries_exceeded") }, resp_key)
    else
      local ok_c, claimed = pcall(function()
        return client:xclaim(TASK, GROUP, CONSUMER, RECLAIM_MIN_IDLE_MS, id)
      end)
      if ok_c and claimed then
        for _, entry in ipairs(claimed) do
          metrics.reclaimed_total = metrics.reclaimed_total + 1
          handle(client, entry[1], fields_to_map(entry[2]))
        end
      end
    end
  end
end

local function run_once(client)
  -- BLOCK ограничен RECLAIM_INTERVAL_SEC, а не 0 (бесконечно) — иначе при
  -- отсутствии новых задач reclaim-sweep никогда бы не запускался.
  local reply = client:xreadgroup(
    "GROUP", GROUP, CONSUMER,
    "COUNT", 10, "BLOCK", RECLAIM_INTERVAL_SEC * 1000,
    "STREAMS", TASK, ">"
  )
  if reply then
    for _, stream in ipairs(reply) do
      for _, entry in ipairs(stream[2]) do
        handle(client, entry[1], fields_to_map(entry[2]))
      end
    end
  end
  reclaim_once(client)
  maybe_push_metrics(client)
end

local function main()
  print(string.format("[luaworker] %s -> %s:%d db=%d group=%s", CONSUMER, HOST, PORT, DB, GROUP))
  local client
  while true do
    local ok, err = pcall(function()
      if not client then
        client = connect()
      end
      run_once(client)
    end)
    if not ok then
      io.stderr:write("[luaworker] error: " .. tostring(err) .. "\n")
      client = nil
      socket.sleep(2) -- backoff и переподключение
    end
  end
end

main()
