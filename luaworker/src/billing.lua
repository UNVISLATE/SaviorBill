-- luaworker/src/billing.lua
-- Модуль взаимодействия Lua-скриптов с бэкендом SaviorBill

local cjson = require("cjson")
local httpc = require("httpc")

local M = {}

local function env(key, default)
  local v = os.getenv(key)
  if v == nil or v == "" then
    return default
  end
  return v
end

local function read_service_token()
  local token = env("LUA_SERVICE_TOKEN")
  if token then
    return token
  end
  local token_file = env(
    "LUA_SERVICE_TOKEN_FILE",
    env("DATA_DIR", "/app/data") .. "/keys/lua_service.token"
  )
  local f = io.open(token_file, "r")
  if f then
    local raw = f:read("*a")
    f:close()
    if raw then
      local trimmed = raw:match("^%s*(.-)%s*$")
      if trimmed and trimmed ~= "" then
        return trimmed
      end
    end
  end
  return "dev-service-token"
end

M._read_service_token = read_service_token

--- import_keys: импорт списка цифровых ключей в указанную услугу.
-- @param service: число (service_id) или строка (slug услуги)
-- @param keys: таблица-массив строк-ключей
-- @return таблица { ok = true, imported = N, duplicates = M, available_total = K }
--         или { ok = false, error = "сообщение об ошибке" }
function M.import_keys(service, keys)
  if type(service) ~= "number" and type(service) ~= "string" then
    return { ok = false, error = "import_keys: service must be an ID (number) or slug (string)" }
  end
  if type(keys) ~= "table" then
    return { ok = false, error = "import_keys: keys must be an array table of strings" }
  end

  local keys_list = {}
  for _, k in ipairs(keys) do
    if type(k) == "string" and k:match("%S") then
      keys_list[#keys_list + 1] = k
    end
  end

  if #keys_list == 0 then
    return { ok = false, error = "import_keys: keys list is empty" }
  end

  local billing_url = env("BILLING_URL", "http://billing:8000")
  local token = read_service_token()

  local payload = {
    service = service,
    keys = keys_list,
  }

  local req = {
    url = billing_url .. "/api/v1/internal/service-keys/import",
    method = "POST",
    headers = {
      ["Content-Type"] = "application/json",
      ["Authorization"] = "Bearer " .. token,
    },
    body = cjson.encode(payload),
    timeout = 10,
  }

  local resp = httpc.internal_request(req)
  if not resp or not resp.ok or tonumber(resp.status) ~= 200 then
    local err_msg = (resp and resp.error) or ("HTTP status " .. tostring(resp and resp.status))
    if resp and resp.body and #resp.body > 0 then
      local ok_json, parsed = pcall(cjson.decode, resp.body)
      if ok_json and parsed and parsed.detail then
        err_msg = tostring(parsed.detail)
      end
    end
    return { ok = false, error = "billing API error: " .. tostring(err_msg) }
  end

  local ok_decode, data = pcall(cjson.decode, resp.body)
  if not ok_decode or type(data) ~= "table" then
    return { ok = false, error = "invalid JSON response from billing" }
  end

  return {
    ok = true,
    imported = data.imported or 0,
    duplicates = data.duplicates or 0,
    available_total = data.available_total or 0,
  }
end

--- send_email: отправка письма через ядро биллинга (Jinja2-рендеринг + настроенный транспорт).
-- @param opts: таблица параметров:
--   to (string, обязательно) - email получателя
--   template (string|number, обязательно) - слаг или ID шаблона из админки
--   context (table, опционально) - таблица переменных для Jinja2 контекста шаблона
--   from_email (string, опционально) - переопределить адрес отправителя
--   from_name (string, опционально) - переопределить имя отправителя
-- @return таблица { ok = true } или { ok = false, error = "сообщение" }
function M.send_email(opts)
  if type(opts) ~= "table" then
    return { ok = false, error = "send_email: options must be a table" }
  end
  if type(opts.to) ~= "string" or not opts.to:match("%S") then
    return { ok = false, error = "send_email: 'to' email address is required" }
  end
  if (type(opts.template) ~= "string" and type(opts.template) ~= "number") or (type(opts.template) == "string" and not opts.template:match("%S")) then
    return { ok = false, error = "send_email: 'template' (slug or id) is required" }
  end

  local billing_url = env("BILLING_URL", "http://billing:8000")
  local token = read_service_token()

  local payload = {
    to = opts.to,
    template = opts.template,
    context = (type(opts.context) == "table") and opts.context or {},
    from_email = (type(opts.from_email) == "string" and opts.from_email:match("%S")) and opts.from_email or nil,
    from_name = (type(opts.from_name) == "string" and opts.from_name:match("%S")) and opts.from_name or nil,
  }

  local req = {
    url = billing_url .. "/api/v1/internal/email/send",
    method = "POST",
    headers = {
      ["Content-Type"] = "application/json",
      ["Authorization"] = "Bearer " .. token,
    },
    body = cjson.encode(payload),
    timeout = 10,
  }

  local resp = httpc.internal_request(req)
  if not resp or not resp.ok or tonumber(resp.status) ~= 200 then
    local err_msg = (resp and resp.error) or ("HTTP status " .. tostring(resp and resp.status))
    if resp and resp.body and #resp.body > 0 then
      local ok_json, parsed = pcall(cjson.decode, resp.body)
      if ok_json and parsed and parsed.detail then
        err_msg = tostring(parsed.detail)
      end
    end
    return { ok = false, error = "billing API error: " .. tostring(err_msg) }
  end

  local ok_decode, data = pcall(cjson.decode, resp.body)
  if not ok_decode or type(data) ~= "table" then
    return { ok = false, error = "invalid JSON response from billing" }
  end

  return { ok = data.ok == true }
end

return M
