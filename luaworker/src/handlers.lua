-- Обработчики задач LuaWorker. Каждый вид задачи (kind) — отдельная функция.

local cjson = require("cjson")
local httpc = require("httpc")
local sbox = require("sbox")
local billing = require("billing")
local socket = require("socket")

local M = {}

local function env(key, default)
  local v = os.getenv(key)
  if v == nil or v == "" then
    return default
  end
  return v
end

-- Компилированные чанки кэшируются по sha256 кода + имени файла. Каждый запуск
-- получает свежий sandbox: _ENV чанка подменяется перед вызовом, а изменяемые
-- локальные состояния/модуль создаются заново внутри каждого выполнения.
local chunk_cache = {}
local chunk_order = {}

local function load_chunk_cached(code, chunkname, sandbox)
  local hash = sbox.sha256_hex(code)
  local key = hash .. "\0" .. chunkname
  local cached = chunk_cache[key]
  if cached then
    local upname = debug.getupvalue(cached, 1)
    if upname == "_ENV" then
      debug.setupvalue(cached, 1, sandbox)
      return cached
    end
    chunk_cache[key] = nil
  end
  local chunk, err = load(code, chunkname, "t", sandbox)
  if not chunk then
    return nil, err
  end
  local upname = debug.getupvalue(chunk, 1)
  if upname == "_ENV" then
    chunk_cache[key] = chunk
    chunk_order[#chunk_order + 1] = key
    local limit = tonumber(env("LUA_CHUNK_CACHE_SIZE", "64")) or 64
    while #chunk_order > math.max(1, limit) do
      local old = table.remove(chunk_order, 1)
      chunk_cache[old] = nil
    end
  end
  return chunk
end

local SENSITIVE_KEY_PARTS = {
  "secret",
  "password",
  "passwd",
  "token",
  "authorization",
  "cookie",
  "api_key",
  "apikey",
  "private_key",
  "credential",
  "signature",
}

local function is_sensitive_key(key)
  local lower = tostring(key):lower()
  for _, part in ipairs(SENSITIVE_KEY_PARTS) do
    if lower:find(part, 1, true) then
      return true
    end
  end
  return false
end

-- Безопасный снимок ctx для диагностического дампа: секреты/токены маскируются,
-- строки и глубина ограничиваются, циклы обрываются.
local function sanitize_ctx(value, depth, seen)
  depth = depth or 0
  if type(value) == "string" then
    if #value > 2048 then
      return value:sub(1, 2048) .. "...[truncated]"
    end
    return value
  end
  if type(value) ~= "table" then
    return value
  end
  if depth >= 8 then
    return "[truncated]"
  end
  if seen[value] then
    return "[cycle]"
  end
  seen[value] = true
  local out = {}
  local count = 0
  for k, item in pairs(value) do
    count = count + 1
    if count > 200 then
      out["_truncated"] = "too many keys"
      break
    end
    local key_s = tostring(k)
    if is_sensitive_key(key_s) then
      out[key_s] = "***"
    else
      out[key_s] = sanitize_ctx(item, depth + 1, seen)
    end
  end
  seen[value] = nil
  return out
end

local function build_diagnostics(payload, meta, logs, err_text, failure, started, script_sha)
  local f = failure or {}
  local current_kb = collectgarbage("count")
  local peak = f.peak_kb or current_kb
  local baseline = f.baseline_kb or current_kb
  local diag_reason = (f.reason == "memory_threshold") and "memory_threshold" or "error"
  local diag = {
    format = "A",
    version = 1,
    created_at = os.date("!%Y-%m-%dT%H:%M:%SZ", os.time()),
    cid = (meta and meta.cid) or "",
    script = payload.script,
    script_id = payload.script_id,
    script_version = payload.script_version,
    script_sha256 = payload.script_sha256 or script_sha,
    reason = diag_reason,
    failure_reason = f.reason or "error",
    peak_memory_kb = math.floor(peak + 0.5),
    baseline_memory_kb = math.floor(baseline + 0.5),
    memory_delta_kb = math.max(0, math.floor(peak - baseline + 0.5)),
    instructions = f.instructions or 0,
    duration_ms = math.max(0, math.floor((socket.gettime() - started) * 1000)),
    stack = {
      frames = f.stack or {},
      traceback = f.traceback or "",
    },
    logs = logs or {},
    error = tostring(err_text or f.message or f.reason or "error"),
    ctx = sanitize_ctx(payload.ctx or {}, 0, {}),
  }
  return diag
end

--- eval: исполнить переданный Lua-код в песочнице.
-- payload: { code = "...", data = { ... } }
-- В коде доступны: data (вход), json (cjson). Возврат кода кладётся в result.
function M.eval(payload)
  assert(payload.code, "eval: требуется поле code")
  local sandbox = {
    data = payload.data,
    json = cjson,
    tostring = tostring,
    tonumber = tonumber,
    pairs = pairs,
    ipairs = ipairs,
    string = sbox.limited_string(),
    table = table,
    math = math,
  }
  local chunk, err = load(payload.code, "task", "t", sandbox)
  if not chunk then
    error("eval/compile: " .. tostring(err))
  end
  return { result = sbox.with_limits(chunk) }
end

--- lint: только скомпилировать код скрипта, ничего не выполняя.
-- payload: { code = "..." }
-- Проверяет синтаксис и что скрипт возвращает таблицу с handle(ctx) — без
-- побочных эффектов (в отличие от eval/run_script*). Используется редактором
-- перед сохранением/публикацией версии.
function M.lint(payload)
  assert(payload.code, "lint: требуется поле code")
  local sandbox = {
    json = cjson,
    http = setmetatable({
      request = function() error("lint: http недоступен") end,
      urlencode = sbox.urlencode,
      urldecode = sbox.urldecode,
      parse_form = sbox.parse_form,
    }, {
      __call = function() error("lint: http недоступен") end,
    }),
    crypto = sbox.make_crypto(),
    billing = {
      import_keys = function() return { ok = true, imported = 0, duplicates = 0, available_total = 0 } end,
      send_email = function() return { ok = true } end,
    },
    cache = { get = function() end, set = function() end, del = function() end, incr = function() end },
    log = sbox.make_logger(),
    tostring = tostring,
    tonumber = tonumber,
    pairs = pairs,
    ipairs = ipairs,
    type = type,
    error = error,
    assert = assert,
    pcall = sbox.safe_pcall,
    xpcall = sbox.safe_xpcall,
    string = sbox.limited_string(),
    table = table,
    math = math,
    os = { time = os.time, date = os.date },
  }
  local chunk, err = load(payload.code, "lint", "t", sandbox)
  if not chunk then
    return { ok = false, error = tostring(err) }
  end
  local ok, mod = pcall(sbox.with_limits, chunk)
  if not ok then
    return { ok = false, error = "runtime error while loading module: " .. tostring(mod) }
  end
  if type(mod) ~= "table" or type(mod.handle) ~= "function" then
    return { ok = false, error = "script must return a table with function handle(ctx)" }
  end
  return { ok = true }
end

--- http: выполнить внешний HTTP-запрос (интеграции, вебхуки).
-- payload: { url, method?, headers?, body?, timeout? }
function M.http(payload)
  return httpc.request(payload)
end

-- Безопасно собрать путь к файлу скрипта внутри LUA_SCRIPTS_DIR.
local function script_path(filename)
  assert(type(filename) == "string" and filename ~= "", "run_script: требуется script")
  if filename:find("%.%.") or filename:sub(1, 1) == "/" then
    error("run_script: недопустимый путь скрипта")
  end
  local dir = env("LUA_SCRIPTS_DIR", "/lua")
  return dir .. "/" .. filename
end

-- Рекурсивно заменить JSON null (cjson.null, userdata) на nil, чтобы скрипты
-- могли использовать привычное `value or default`. Ключи со значением null
-- просто исчезают из таблицы.
local function strip_null(v)
  if v == cjson.null then
    return nil
  end
  if type(v) == "table" then
    for k, item in pairs(v) do
      v[k] = strip_null(item)
    end
  end
  return v
end

-- Локальный иммутабельный кэш артефактов для кластера без общего диска.
local function cache_dir_for(cache_key)
  local base = env("LUA_CACHE_DIR", "/tmp/lua_cache")
  return base .. "/" .. cache_key
end

local function header_ci(headers, name)
  if type(headers) ~= "table" then
    return nil
  end
  local wanted = name:lower()
  for k, v in pairs(headers) do
    if tostring(k):lower() == wanted then
      return v
    end
  end
  return nil
end

local function file_sha256(path)
  local f = io.open(path, "rb")
  if not f then
    return nil
  end
  local code = f:read("*a")
  f:close()
  if code == nil then
    return nil
  end
  return sbox.sha256_hex(code)
end

local function artifact_id_text(v)
  -- cjson декодирует JSON-числа как Lua double; tostring(68) => "68.0",
  -- что даёт невалидный cache_key и путь URL для числовых id/version.
  if type(v) == "number" then
    local n = math.floor(v)
    if n == v then
      return string.format("%d", n)
    end
  end
  return tostring(v)
end

local function fetch_artifact(payload)
  local script_id = payload.script_id
  local version = payload.script_version
  if
    script_id == nil
    or script_id == cjson.null
    or version == nil
    or version == cjson.null
  then
    return nil, "missing script_id/script_version for pull"
  end

  local expected_sha = payload.script_sha256
  if expected_sha == cjson.null then
    expected_sha = nil
  end
  if expected_sha ~= nil then
    expected_sha = tostring(expected_sha):lower()
    if not expected_sha:match("^[0-9a-f]+$") or #expected_sha ~= 64 then
      return nil, "invalid script_sha256"
    end
  end

  local id_text = artifact_id_text(script_id)
  local version_text = artifact_id_text(version)
  local cache_key = tostring(expected_sha or (id_text .. "_v" .. version_text))
  if not cache_key:match("^[A-Za-z0-9_%-]+$") then
    return nil, "invalid cache_key"
  end
  local dir = cache_dir_for(cache_key)
  local init_path = dir .. "/init.lua"
  local f = io.open(init_path, "rb")
  if f then
    local code = f:read("*a")
    f:close()
    if code ~= nil then
      if not expected_sha or sbox.sha256_hex(code) == expected_sha then
        return code, dir
      end
      -- Повреждённый локальный кэш не исполняем: пробуем скачать заново.
      os.remove(init_path)
    end
  end

  local billing_url = env("BILLING_URL", "http://billing:8000")
  local token = billing._read_service_token()
  local url = string.format("%s/api/v1/internal/lua/artifacts/%s/%s", billing_url, id_text, version_text)
  local resp = httpc.internal_request({
    url = url,
    method = "GET",
    headers = {
      ["Authorization"] = "Bearer " .. token,
    },
    timeout = 15,
  })
  if not resp or not resp.ok or tonumber(resp.status) ~= 200 or not resp.body then
    return nil, "artifact pull failed: " .. tostring(resp and (resp.error or resp.status) or "unknown")
  end

  local headers = resp.headers or {}
  local header_sha = header_ci(headers, "x-artifact-sha256")
  if header_sha then
    header_sha = tostring(header_sha):lower()
    if not header_sha:match("^[0-9a-f]+$") or #header_sha ~= 64 then
      return nil, "invalid X-Artifact-SHA256 from billing"
    end
  end
  if expected_sha and header_sha and header_sha ~= expected_sha then
    return nil, "artifact sha256 mismatch between payload and billing headers"
  end
  local want_sha = expected_sha or header_sha
  if not want_sha then
    return nil, "artifact sha256 is required for integrity verification"
  end
  local actual_sha = sbox.sha256_hex(resp.body)
  if actual_sha ~= want_sha then
    return nil, "artifact sha256 mismatch"
  end

  local art_type = header_ci(headers, "x-artifact-type") or "lua"
  local tmp_dir = dir .. ".tmp." .. tostring(os.time())
  local mk = os.execute("mkdir -p " .. string.format("%q", tmp_dir))
  if mk ~= true and mk ~= 0 then
    return nil, "cannot create artifact temp dir"
  end

  local cleanup_tmp = function()
    os.execute("rm -rf " .. string.format("%q", tmp_dir))
  end

  if art_type == "tar.gz" then
    local tgz = tmp_dir .. "/bundle.tar.gz"
    local tf, terr = io.open(tgz, "wb")
    if not tf then
      cleanup_tmp()
      return nil, "cannot write temp bundle: " .. tostring(terr)
    end
    tf:write(resp.body)
    tf:close()
    local ok = os.execute("tar -xzf " .. string.format("%q", tgz) .. " -C " .. string.format("%q", tmp_dir))
    os.remove(tgz)
    if ok ~= true and ok ~= 0 then
      cleanup_tmp()
      return nil, "failed to extract lua tar.gz bundle"
    end
  else
    local lf, lerr = io.open(tmp_dir .. "/init.lua", "wb")
    if not lf then
      cleanup_tmp()
      return nil, "cannot write temp script: " .. tostring(lerr)
    end
    lf:write(resp.body)
    lf:close()
  end

  local extracted_hash = file_sha256(tmp_dir .. "/init.lua")
  if not extracted_hash or extracted_hash ~= want_sha then
    cleanup_tmp()
    return nil, "extracted init.lua sha256 mismatch"
  end

  os.execute("mv -f " .. string.format("%q", tmp_dir) .. " " .. string.format("%q", dir))
  local rf = io.open(init_path, "rb")
  if not rf then
    return nil, "init.lua missing in artifact"
  end
  local code = rf:read("*a")
  rf:close()
  if code == nil or sbox.sha256_hex(code) ~= want_sha then
    os.remove(init_path)
    return nil, "cached init.lua sha256 mismatch"
  end
  return code, dir
end

--- run_script: загрузить файл скрипта из монтируемой папки (или кэша/HTTP pull)
-- и выполнить его handle(ctx).
-- payload: { script = "services/x.lua", script_id?, script_version?, script_sha256?, ctx = { ... } }
function M.run_script(payload, meta)
  local started = socket.gettime()
  collectgarbage("collect")
  sbox.clear_failure()
  local logger, log_entries = sbox.make_logger()
  local cache_api, close_cache = sbox.make_cache()
  local script_sha = nil

  local function execute()
    local path = script_path(payload.script)
    local code = nil
    local artifact_dir = nil
    local expected_sha = payload.script_sha256
    if expected_sha ~= nil then
      expected_sha = tostring(expected_sha):lower()
      if not expected_sha:match("^[0-9a-f]+$") or #expected_sha ~= 64 then
        error("run_script: недопустимый script_sha256")
      end
    end
    local source = io.open(path, "rb")
    if source then
      code = source:read("*a")
      source:close()
      if code ~= nil and expected_sha and sbox.sha256_hex(code) ~= expected_sha then
        -- Локальный файл повреждён/не той версии — пробуем получить корректный артефакт.
        code = nil
      end
    end
    if not code then
      code, artifact_dir = fetch_artifact(payload)
      if not code then
        error("run_script: файл не найден и pull не удался: " .. tostring(artifact_dir))
      end
    end
    script_sha = sbox.sha256_hex(code)

    if artifact_dir and env("ALLOW_NATIVE_LUA_MODULES", "false") == "true" then
      local prev_cpath = package.cpath
      if not prev_cpath:find(artifact_dir, 1, true) then
        package.cpath = artifact_dir .. "/?.so;" .. prev_cpath
      end
    end

    local http_api = setmetatable({
      request = httpc.request,
      urlencode = sbox.urlencode,
      urldecode = sbox.urldecode,
      parse_form = sbox.parse_form,
    }, {
      __call = function(_, p)
        return httpc.request(p)
      end,
    })

    local function shallow_copy(t)
      local out = {}
      for k, v in pairs(t) do
        out[k] = v
      end
      return out
    end

    local billing_api = {
      import_keys = billing.import_keys,
      send_email = billing.send_email,
    }

    -- Песочница: даём json, http, crypto, cache, log (не os/io и без приватных токенов).
    local sandbox = {
      json = shallow_copy(cjson),
      http = http_api,
      billing = billing_api,
      crypto = sbox.make_crypto(),
      cache = cache_api,
      log = logger,
      tostring = tostring,
      tonumber = tonumber,
      pairs = pairs,
      ipairs = ipairs,
      type = type,
      error = error,
      assert = assert,
      pcall = sbox.safe_pcall,
      xpcall = sbox.safe_xpcall,
      string = sbox.limited_string(),
      table = shallow_copy(table),
      math = shallow_copy(math),
      os = { time = os.time, date = os.date },
    }
    local chunk, lerr = load_chunk_cached(code, "@" .. path, sandbox)
    if not chunk then
      error("run_script/compile: " .. tostring(lerr), 0)
    end

    local mod = sbox.with_limits(chunk)
    if type(mod) ~= "table" or type(mod.handle) ~= "function" then
      error("run_script: скрипт должен вернуть таблицу с функцией handle(ctx)", 0)
    end

    local res = sbox.with_limits(mod.handle, strip_null(payload.ctx or {}))
    if type(res) ~= "table" then
      error("run_script: handle должен вернуть таблицу { public, private }", 0)
    end
    return {
      ok = res.ok,
      public = res.public or {},
      private = res.private or {},
      status = res.status,
      state = res.state,
      poll = res.poll,
      error = res.error,
      retryable = res.retryable,
      expires_at = res.expires_at,
      next_run = res.next_run,
      logs = log_entries,
    }
  end

  local ok, res = pcall(execute)
  pcall(close_cache)
  if not ok then
    local failure = sbox.last_failure()
    local reason = "error"
    if failure and (failure.reason == "timeout" or failure.reason == "memory_threshold") then
      reason = failure.reason
    end
    local diagnostics = build_diagnostics(
      payload, meta, log_entries, res, failure, started, script_sha
    )
    return {
      __error = true,
      error = tostring(res),
      reason = reason,
      retryable = false,
      logs = log_entries,
      diagnostics = diagnostics,
    }
  end
  return res
end

--- run_script_sandbox: как run_script, но с заглушенным http —
-- безопасный test-run для редактора (без реальных внешних вызовов).
-- payload: { code = "...", ctx = { ... } } — код передаётся напрямую (можно
-- гонять несохранённый черновик), а не читается из файла.
function M.run_script_sandbox(payload, meta)
  assert(payload.code, "run_script_sandbox: требуется поле code")
  local started = socket.gettime()
  collectgarbage("collect")
  sbox.clear_failure()
  local logger, log_entries = sbox.make_logger()
  local cache_api, close_cache = sbox.make_cache()
  local script_sha = nil

  local function execute()
    script_sha = sbox.sha256_hex(payload.code)
    local stub_http = setmetatable({
      request = function(p)
        logger.warn("http вызов подавлен в песочнице test-run: " .. tostring(p and p.url))
        return { ok = false, status = 0, body = "", error = "sandboxed: external http disabled" }
      end,
      urlencode = sbox.urlencode,
      urldecode = sbox.urldecode,
      parse_form = sbox.parse_form,
    }, {
      __call = function(_, p)
        logger.warn("http вызов подавлен в песочнице test-run: " .. tostring(p and p.url))
        return { ok = false, status = 0, body = "", error = "sandboxed: external http disabled" }
      end,
    })

    local sandbox = {
      json = cjson,
      http = stub_http,
      billing = {
        import_keys = function(service, keys)
          logger.info("billing.import_keys вызван в test-run для услуги: " .. tostring(service) .. ", ключей: " .. tostring(keys and #keys or 0))
          return { ok = true, imported = (keys and #keys) or 0, duplicates = 0, available_total = (keys and #keys) or 0 }
        end,
        send_email = function(opts)
          logger.info("billing.send_email called in test-run for: " .. tostring(opts and opts.to) .. ", template: " .. tostring(opts and opts.template))
          return { ok = true }
        end,
      },
      crypto = sbox.make_crypto(),
      cache = cache_api,
      log = logger,
      tostring = tostring,
      tonumber = tonumber,
      pairs = pairs,
      ipairs = ipairs,
      type = type,
      error = error,
      assert = assert,
      pcall = sbox.safe_pcall,
      xpcall = sbox.safe_xpcall,
      string = sbox.limited_string(),
      table = table,
      math = math,
      os = { time = os.time, date = os.date },
    }
    local chunk, lerr = load_chunk_cached(payload.code, "@test-run", sandbox)
    if not chunk then
      error("run_script_sandbox/compile: " .. tostring(lerr), 0)
    end

    local mod = sbox.with_limits(chunk)
    if type(mod) ~= "table" or type(mod.handle) ~= "function" then
      error("run_script_sandbox: скрипт должен вернуть таблицу с функцией handle(ctx)", 0)
    end

    local res = sbox.with_limits(mod.handle, strip_null(payload.ctx or {}))
    if type(res) ~= "table" then
      error("run_script_sandbox: handle должен вернуть таблицу { public, private }", 0)
    end
    return {
      ok = res.ok,
      public = res.public or {},
      private = res.private or {},
      status = res.status,
      state = res.state,
      poll = res.poll,
      error = res.error,
      retryable = res.retryable,
      expires_at = res.expires_at,
      next_run = res.next_run,
      logs = log_entries,
    }
  end

  local ok, res = pcall(execute)
  pcall(close_cache)
  if not ok then
    local failure = sbox.last_failure()
    local reason = "error"
    if failure and (failure.reason == "timeout" or failure.reason == "memory_threshold") then
      reason = failure.reason
    end
    local diagnostics = build_diagnostics(
      payload, meta, log_entries, res, failure, started, script_sha
    )
    return {
      __error = true,
      error = tostring(res),
      reason = reason,
      retryable = false,
      logs = log_entries,
      diagnostics = diagnostics,
    }
  end
  return res
end

--- Диспетчер по типу задачи.
function M.dispatch(kind, payload, meta)
  local fn = M[kind]
  if type(fn) ~= "function" or kind == "dispatch" then
    error("неизвестный вид задачи: " .. tostring(kind))
  end
  if meta ~= nil then
    return fn(payload, meta)
  end
  return fn(payload)
end

return M
