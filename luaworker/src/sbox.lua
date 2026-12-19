-- Библиотека песочницы LuaWorker: логирование выполнения, криптография и кэш.
-- Эти наборы функций пробрасываются в скрипты (run_script).

local cjson = require("cjson")
local socket = require("socket")

local M = {}

local function env(key, default)
  local v = os.getenv(key)
  if v == nil or v == "" then
    return default
  end
  return v
end

-- Логгер выполнения: собирает записи { ts, level, msg } и возвращает их ядру.
function M.make_logger()
  local entries = {}
  local function record(level, ...)
    local parts = {}
    for i = 1, select("#", ...) do
      parts[#parts + 1] = tostring(select(i, ...))
    end
    entries[#entries + 1] = {
      ts = os.time(),
      level = level,
      msg = table.concat(parts, " "),
    }
  end
  local api = setmetatable({
    info = function(...) record("info", ...) end,
    warn = function(...) record("warn", ...) end,
    error = function(...) record("error", ...) end,
    entries = entries,
  }, {
    -- log("...") == log.info("...")
    __call = function(_, ...) record("info", ...) end,
  })
  return api, entries
end

-- Криптография поверх OpenSSL (luaossl). hex/base64 — чистый Lua.
local B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

local function b64encode(data)
  local out = {}
  local len = #data
  local i = 1
  while i <= len do
    local a = string.byte(data, i) or 0
    local b = string.byte(data, i + 1)
    local c = string.byte(data, i + 2)
    local n = a * 65536 + (b or 0) * 256 + (c or 0)
    local c1 = math.floor(n / 262144) % 64
    local c2 = math.floor(n / 4096) % 64
    local c3 = math.floor(n / 64) % 64
    local c4 = n % 64
    out[#out + 1] = string.sub(B64, c1 + 1, c1 + 1)
    out[#out + 1] = string.sub(B64, c2 + 1, c2 + 1)
    out[#out + 1] = b and string.sub(B64, c3 + 1, c3 + 1) or "="
    out[#out + 1] = c and string.sub(B64, c4 + 1, c4 + 1) or "="
    i = i + 3
  end
  return table.concat(out)
end

local _b64lookup
local function b64decode(data)
  if not _b64lookup then
    _b64lookup = {}
    for idx = 1, #B64 do
      _b64lookup[string.sub(B64, idx, idx)] = idx - 1
    end
  end
  data = string.gsub(data, "[^" .. B64 .. "=]", "")
  local out = {}
  local i = 1
  while i <= #data do
    local c1 = _b64lookup[string.sub(data, i, i)] or 0
    local c2 = _b64lookup[string.sub(data, i + 1, i + 1)] or 0
    local c3ch = string.sub(data, i + 2, i + 2)
    local c4ch = string.sub(data, i + 3, i + 3)
    local c3 = _b64lookup[c3ch] or 0
    local c4 = _b64lookup[c4ch] or 0
    local n = c1 * 262144 + c2 * 4096 + c3 * 64 + c4
    out[#out + 1] = string.char(math.floor(n / 65536) % 256)
    if c3ch ~= "=" and c3ch ~= "" then
      out[#out + 1] = string.char(math.floor(n / 256) % 256)
    end
    if c4ch ~= "=" and c4ch ~= "" then
      out[#out + 1] = string.char(n % 256)
    end
    i = i + 4
  end
  return table.concat(out)
end

local function to_hex(bin)
  return (string.gsub(bin, ".", function(ch)
    return string.format("%02x", string.byte(ch))
  end))
end

local function urlencode(v)
  if type(v) == "table" then
    local parts = {}
    for k, val in pairs(v) do
      local ek = urlencode(tostring(k))
      local ev = urlencode(tostring(val))
      parts[#parts + 1] = ek .. "=" .. ev
    end
    table.sort(parts)
    return table.concat(parts, "&")
  end
  local s = tostring(v)
  return (s:gsub("[^%w%-_%.~]", function(c)
    return string.format("%%%02X", string.byte(c))
  end))
end

local function urldecode(s)
  s = tostring(s or ""):gsub("+", " ")
  return (s:gsub("%%(%x%x)", function(hex)
    return string.char(tonumber(hex, 16))
  end))
end

local function parse_form(body)
  local res = {}
  if type(body) ~= "string" or body == "" then
    return res
  end
  for pair in body:gmatch("[^&]+") do
    local eq = pair:find("=")
    if eq then
      local k = urldecode(pair:sub(1, eq - 1))
      local v = urldecode(pair:sub(eq + 1))
      res[k] = v
    else
      local k = urldecode(pair)
      res[k] = ""
    end
  end
  return res
end

function M.make_crypto()
  local ok_d, digest = pcall(require, "openssl.digest")
  local ok_h, hmac = pcall(require, "openssl.hmac")

  local function hash(algo, s)
    if not ok_d then
      error("crypto: openssl.digest недоступен")
    end
    return to_hex(digest.new(algo):final(s))
  end

  return {
    base64_encode = b64encode,
    base64_decode = b64decode,
    url_encode = urlencode,
    url_decode = urldecode,
    hex = to_hex,
    md5 = function(s) return hash("md5", s) end,
    sha1 = function(s) return hash("sha1", s) end,
    sha256 = function(s) return hash("sha256", s) end,
    sha512 = function(s) return hash("sha512", s) end,
    hmac_sha256 = function(key, s)
      if not ok_h then
        error("crypto: openssl.hmac недоступен")
      end
      return to_hex(hmac.new(key, "sha256"):final(s))
    end,
    hmac_sha512 = function(key, s)
      if not ok_h then
        error("crypto: openssl.hmac недоступен")
      end
      return to_hex(hmac.new(key, "sha512"):final(s))
    end,
  }
end

-- Текущий дедлайн исполнения задачи (epoch-секунды) и порог памяти (КБ).
-- Устанавливаются main.lua на задачу и сбрасываются после неё.
local current_deadline = nil
local current_memory_limit_kb = nil
local last_failure = nil

function M.set_deadline(ts)
  current_deadline = ts
end

function M.remaining_time()
  if current_deadline == nil then
    return nil
  end
  return current_deadline - socket.gettime()
end

function M.time_expired()
  return current_deadline ~= nil and socket.gettime() >= current_deadline
end

function M.set_memory_limit_mb(mb)
  if mb == nil or tonumber(mb) == nil or tonumber(mb) <= 0 then
    current_memory_limit_kb = nil
  else
    current_memory_limit_kb = tonumber(mb) * 1024
  end
end

function M.get_memory_limit_kb()
  return current_memory_limit_kb
end

function M.last_failure()
  return last_failure
end

function M.clear_failure()
  last_failure = nil
end

-- Кэш поверх Valkey (redis-lua). Ключи изолируются префиксом.
-- Возвращает (cache_api, close_fn): соединение открывается лениво, ограничено
-- таймаутом и дедлайном задачи, а close_fn обязательно закрывает сокет после
-- выполнения (включая путь ошибки) — на задачу не остаётся открытых FD.
function M.make_cache()
  local redis = require("redis")
  local host = env("VALKEY_HOST", "valkey")
  local port = tonumber(env("VALKEY_PORT", "6379"))
  local db = tonumber(env("VALKEY_DB", "0"))
  local prefix = env("LUA_CACHE_PREFIX", "luacache:")
  local base_timeout = tonumber(env("LUA_CACHE_TIMEOUT_SEC", "2")) or 2
  local conn = nil

  local function close_conn()
    if conn then
      local sock = conn.network and conn.network.socket
      if sock and sock.close then
        pcall(function() sock:close() end)
      end
      conn = nil
    end
  end

  local function check_deadline()
    local remaining = M.remaining_time()
    if remaining ~= nil and remaining <= 0 then
      error("luaworker timeout: deadline exceeded", 0)
    end
  end

  local function op_timeout()
    local remaining = M.remaining_time()
    if remaining == nil then
      return base_timeout
    end
    if remaining <= 0 then
      error("luaworker timeout: deadline exceeded", 0)
    end
    return math.max(0.05, math.min(base_timeout, remaining))
  end

  local function client()
    check_deadline()
    if not conn then
      local timeout = op_timeout()
      local sock = socket.tcp()
      sock:settimeout(timeout)
      local ok, err = sock:connect(host, port)
      if not ok then
        pcall(function() sock:close() end)
        error("cache: failed to connect to Valkey: " .. tostring(err), 0)
      end
      local okc, c = pcall(redis.connect, { socket = sock })
      if not okc or not c then
        pcall(function() sock:close() end)
        error("cache: " .. tostring(c), 0)
      end
      conn = c
      if db and db > 0 then
        pcall(function() conn.network.socket:settimeout(timeout) end)
        conn:select(db)
      end
    end
    return conn
  end

  local function run(cmd, ...)
    check_deadline()
    local c = client()
    local timeout = op_timeout()
    pcall(function() c.network.socket:settimeout(timeout) end)
    local res = c[cmd](c, ...)
    check_deadline()
    return res
  end

  local api = {
    get = function(key)
      local v = run("get", prefix .. tostring(key))
      if v == nil or v == false then
        return nil
      end
      return v
    end,
    set = function(key, value, ttl)
      local k = prefix .. tostring(key)
      if ttl and tonumber(ttl) and tonumber(ttl) > 0 then
        return run("set", k, tostring(value), "EX", math.floor(tonumber(ttl)))
      end
      return run("set", k, tostring(value))
    end,
    del = function(key)
      return run("del", prefix .. tostring(key))
    end,
    incr = function(key)
      return run("incr", prefix .. tostring(key))
    end,
  }
  return api, close_conn
end

M.to_hex = to_hex
M.urlencode = urlencode
M.urldecode = urldecode
M.parse_form = parse_form
M.encode_json = cjson.encode
M.decode_json = cjson.decode

-- Ограничения ресурсов для пользовательского кода -------------------------
-- Без них `while true do end` в скрипте занимает процесс воркера навсегда
-- (питоновский таймаут на стороне billing прерывает только ожидание ответа,
-- но не само выполнение), а `string.rep("x", 2^30)` мгновенно съедает память
--.

local DEFAULT_MAX_INSTRUCTIONS = 50000000
local DEFAULT_MAX_STRING_BYTES = 1048576
local LIMIT_SENTINEL = {}
local TIMEOUT_SENTINEL = {}
local MEMORY_SENTINEL = {}

local function is_sentinel(err)
  return err == LIMIT_SENTINEL or err == TIMEOUT_SENTINEL or err == MEMORY_SENTINEL
end

--- Безопасный pcall для песочницы: не перехватывает ошибки лимитов/таймаута/памяти.
function M.safe_pcall(fn, ...)
  local res = table.pack(pcall(fn, ...))
  if not res[1] and is_sentinel(res[2]) then
    error(res[2], 0)
  end
  return table.unpack(res, 1, res.n)
end

--- Безопасный xpcall для песочницы: не позволяет скрыть лимиты/таймаут/память.
function M.safe_xpcall(fn, msgh, ...)
  local function wrapped_msgh(err)
    if is_sentinel(err) then
      return err
    end
    if type(msgh) == "function" then
      return msgh(err)
    end
    return err
  end
  local res = table.pack(xpcall(fn, wrapped_msgh, ...))
  if not res[1] and is_sentinel(res[2]) then
    error(res[2], 0)
  end
  return table.unpack(res, 1, res.n)
end

--- Копия стандартного `string` с ограниченным `rep`.
function M.limited_string()
  local max_bytes = tonumber(env("LUA_MAX_STRING_BYTES", tostring(DEFAULT_MAX_STRING_BYTES)))
  local safe = setmetatable({}, { __index = string })
  safe.rep = function(s, n, sep)
    n = tonumber(n) or 0
    if n > 0 then
      local unit = #tostring(s) + #tostring(sep or "")
      if unit * n > max_bytes then
        error("string.rep: результат больше " .. max_bytes .. " байт")
      end
    end
    return string.rep(s, n, sep)
  end
  return safe
end

local function capture_stack_frames()
  local frames = {}
  for level = 2, 16 do
    local info = debug.getinfo(level, "nSl")
    if not info then
      break
    end
    frames[#frames + 1] = {
      name = info.name,
      what = info.what,
      source = info.short_src or info.source,
      line = info.currentline,
    }
  end
  return frames
end

--- Выполнить `fn(...)` с лимитом инструкций, wall-clock дедлайном и порогом памяти.
-- Хук ставится на текущую корутину; `debug` в песочницу не пробрасывается,
-- поэтому снять лимит изнутри скрипта нельзя.
function M.with_limits(fn, ...)
  local budget = tonumber(env("LUA_MAX_INSTRUCTIONS", tostring(DEFAULT_MAX_INSTRUCTIONS)))
  -- Считаем пачками: хук на каждую инструкцию сам по себе дорог, но 20k
  -- инструкций достаточно часто для своевременного wall-clock/памяти контроля.
  local step = math.min(20000, math.max(1000, math.floor(budget / 10)))
  local used = 0
  local started = socket.gettime()
  local baseline_kb = collectgarbage("count")
  local peak_kb = baseline_kb
  local failure = nil
  last_failure = nil

  local function note_failure(reason, err)
    if failure ~= nil then
      return
    end
    local label = reason
    if reason == "timeout" then
      label = "luaworker timeout: превышен таймаут выполнения"
    elseif reason == "memory_threshold" then
      label = "превышен порог памяти Lua (" .. tostring(current_memory_limit_kb and math.floor(current_memory_limit_kb) or 0) .. " KB)"
    elseif reason == "instructions" then
      label = "превышен лимит в " .. tostring(budget) .. " инструкций"
    else
      label = tostring(err)
    end
    local trace = debug.traceback(tostring(err ~= nil and err or label), 2)
    failure = {
      reason = reason,
      message = label,
      baseline_kb = baseline_kb,
      peak_kb = math.max(peak_kb, collectgarbage("count")),
      instructions = used,
      duration_ms = math.max(0, math.floor((socket.gettime() - started) * 1000)),
      traceback = trace,
      stack = capture_stack_frames(),
    }
  end

  debug.sethook(function()
    local now_kb = collectgarbage("count")
    if now_kb > peak_kb then
      peak_kb = now_kb
    end
    if current_deadline ~= nil and socket.gettime() >= current_deadline then
      debug.sethook()
      error(TIMEOUT_SENTINEL, 0)
    end
    if current_memory_limit_kb ~= nil and (now_kb - baseline_kb) >= current_memory_limit_kb then
      debug.sethook()
      error(MEMORY_SENTINEL, 0)
    end
    used = used + step
    if used >= budget then
      debug.sethook()
      error(LIMIT_SENTINEL, 0)
    end
  end, "", step)

  local res = table.pack(xpcall(fn, function(err)
    -- Снимаем хук до сбора снимка, чтобы диагностика сама не сработала как лимит.
    debug.sethook()
    local current_kb = collectgarbage("count")
    if current_kb > peak_kb then
      peak_kb = current_kb
    end
    if err == TIMEOUT_SENTINEL then
      note_failure("timeout", nil)
    elseif err == MEMORY_SENTINEL then
      note_failure("memory_threshold", nil)
    elseif err == LIMIT_SENTINEL then
      note_failure("instructions", nil)
    else
      note_failure("error", err)
    end
    return err
  end, ...))
  debug.sethook()
  last_failure = failure
  if not res[1] then
    if res[2] == TIMEOUT_SENTINEL then
      error("luaworker timeout: превышен таймаут выполнения", 0)
    elseif res[2] == MEMORY_SENTINEL then
      error(
        "превышен порог памяти Lua ("
          .. tostring(current_memory_limit_kb and math.floor(current_memory_limit_kb) or 0)
          .. " KB)",
        0
      )
    elseif res[2] == LIMIT_SENTINEL then
      error("превышен лимит в " .. tostring(budget) .. " инструкций", 0)
    end
    error(res[2], 0)
  end
  return table.unpack(res, 2, res.n)
end

-- HMAC-SHA256(hex) — используется в main.lua для подписи шины lua:tasks,
-- а также доступен как sbox.make_crypto() внутри пользовательских скриптов.
function M.hmac_sha256_hex(key, s)
  local ok_h, hmac = pcall(require, "openssl.hmac")
  if not ok_h then
    error("crypto: openssl.hmac недоступен (нужен для подписи шины)")
  end
  return to_hex(hmac.new(key, "sha256"):final(s))
end

function M.sha256_hex(s)
  local ok_d, digest = pcall(require, "openssl.digest")
  if not ok_d then
    error("crypto: openssl.digest недоступен (нужен модуль luaossl)")
  end
  return to_hex(digest.new("sha256"):final(s))
end

return M
