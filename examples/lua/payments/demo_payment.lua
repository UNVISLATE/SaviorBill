-- Демонстрационный платёжный скрипт (единый, action-driven).
--
-- Один скрипт обрабатывает все действия платежа. Ядро передаёт:
--   ctx = {
--     action  = "create" | "callback" | "check" | "refund",
--     idempotency_key = "pay:<id>:<action>", -- стабилен для retry/reclaim операции
--     lua     = { id, slug, name, kind, actions, settings },
--     user    = { id, login, email, ... },
--     payment = {
--       id, amount, currency, base_amount, base_currency, fx_rate,
--       target, user_svc_id, external_id, return_url,
--       provider_data = { slug, secrets = {...}, extra = {...}, currency },
--     },
--     request = { method, ip, headers = {...}, query = {...}, body = {...} },
--               -- присутствует только для action = "callback"
--   }
-- Секреты платёжки — в ctx.payment.provider_data.secrets.
--
-- handle(ctx) обязан вернуть { public = {...}, private = {...} }:
--   create   → public.pay_url, private.external_id
--   callback → private.ok (подпись валидна), private.paid|failed,
--              private.paid_amount/paid_currency, private.payment_id | external_id
--   check    → private.ok, private.paid|failed, private.paid_amount/paid_currency,
--              private.external_id
--   refund   → private.ok, private.refunded
-- Повторный create/refund с тем же ctx.idempotency_key не должен создавать
-- второе внешнее действие (используйте ключ в idempotency-заголовке провайдера).
--
-- ВАЖНО: callback (вебхук) — доверенный канал: скрипт сам проверяет подпись,
-- ядро полагается на его ответ. check инициируется ядром и должен
-- перепроверять статус запросом к API провайдера.
--
-- В песочнице доступны наборы: log(...)/log.info/warn/error (лог выполнения,
-- сохраняется в Valkey на время), crypto (sha256/md5/hmac_sha256/base64_*),
-- cache (get/set/del/incr поверх Valkey).

local M = {}

local function truthy(v)
  return v == true or v == "true" or v == "1" or v == 1
end

local function provider(ctx)
  local pay = ctx.payment or {}
  return pay.provider_data or {}
end

local function do_create(ctx)
  local pay = ctx.payment or {}
  local prov = provider(ctx)
  local settings = prov.secrets or {}
  log("create payment", pay.id, "provider", prov.slug)
  -- Боевая интеграция: POST в API провайдера с ключами из settings.
  -- external_id стабилен для retry: привязан к платежу, а не ко времени.
  local ext = string.format("pay_%s", tostring(pay.id or 0))
  local base = pay.return_url or (settings.pay_base or "https://example.test/pay")
  -- Демонстрация кэша: помним external_id по нашему payment.id (TTL 1 час).
  if pay.id then
    pcall(function() cache.set("ext:" .. tostring(pay.id), ext, 3600) end)
  end
  return {
    public = {
      pay_url = base .. "?txn=" .. ext,
      amount = pay.amount,
      currency = pay.currency,
    },
    private = { external_id = ext, provider = prov.slug },
  }
end

local function do_callback(ctx)
  local prov = provider(ctx)
  local settings = prov.secrets or {}
  local req = ctx.request or {}
  local payload = req.method == "GET" and (req.query or {}) or (req.body or {})
  log("callback", "provider", prov.slug, "method", req.method)

  -- Проверка подписи: HMAC-SHA256 при наличии hmac_key, иначе общий секрет.
  local ok = false
  if settings.hmac_key ~= nil and payload.hmac ~= nil then
    local expected = crypto.hmac_sha256(tostring(settings.hmac_key),
      tostring(payload.payment_id or ""))
    ok = (tostring(payload.hmac) == expected)
  elseif settings.secret ~= nil and payload.sign ~= nil then
    ok = (tostring(payload.sign) == tostring(settings.secret))
  end
  local paid = truthy(payload.success)
  return {
    public = {},
    private = {
      ok = ok,
      paid = paid,
      failed = truthy(payload.failed),
      paid_amount = paid and payload.amount ~= nil and tostring(payload.amount) or nil,
      paid_currency = paid and payload.amount ~= nil and tostring(payload.currency or "RUB") or nil,
      payment_id = payload.payment_id,
      external_id = payload.external_id,
    },
  }
end

local function do_check(ctx)
  -- Боевая интеграция: запрос статуса к API провайдера по external_id.
  local pay = ctx.payment or {}
  return {
    public = {},
    private = {
      ok = true,
      paid = false,
      paid_amount = tostring(pay.amount or "0"),
      paid_currency = tostring(pay.currency or "RUB"),
      external_id = pay.external_id,
    },
  }
end

local function do_refund(ctx)
  -- Боевая интеграция: POST на возврат в API провайдера.
  local pay = ctx.payment or {}
  return {
    public = {},
    private = { ok = true, refunded = true, external_id = pay.external_id },
  }
end

local _DISPATCH = {
  create = do_create,
  callback = do_callback,
  check = do_check,
  refund = do_refund,
}

function M.handle(ctx)
  local fn = _DISPATCH[ctx.action or "create"]
  if fn == nil then
    return { public = {}, private = { ok = false, error = "unknown action" } }
  end
  return fn(ctx)
end

return M
