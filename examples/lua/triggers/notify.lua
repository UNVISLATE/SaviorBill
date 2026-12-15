-- Пример триггерного Lua-скрипта (простой).
--
-- Триггер связывает доменное событие (регистрация пользователя, выдача услуги,
-- оплата и т.п.) с действием. Это действие-скрипт: получает контекст события и
-- может, например, отправить уведомление во внешний webhook (Telegram-бот,
-- корпоративный чат, CRM) или выполнить любую другую интеграцию.
--
-- Контракт (см. lua/schemas/trigger.py):
--   ctx = {
--     event  = "user.registered" | "service.delivered" | "payment.paid" | ...,
--     config = { ... },   -- полная конфигурация действия триггера (из админки)
--     data   = { ... },   -- данные, из-за которых сработал триггер
--     lua    = { id, settings, ... },
--   }
-- Триггеры исполняются из event-outbox (retry/DLQ): внешняя ошибка должна
-- выбрасываться через error(...), чтобы событие было повторено, а не потеряно.
--
-- Конфигурация действия (ctx.config.*):
--   webhook_url  — (опц.) URL, на который отправить POST с телом события;
--   message      — (опц.) произвольный текст-подпись для уведомления.

local M = {}

function M.handle(ctx)
  local event = ctx.event or "unknown"
  local config = ctx.config or {}
  local data = ctx.data or {}

  log.info("trigger fired", event)

  local url = config.webhook_url
  if url == nil or url == "" then
    -- Webhook не настроен — просто логируем и выходим успешно.
    return { public = {}, private = { ok = true, event = event, sent = false } }
  end

  local payload = json.encode({
    event = event,
    message = config.message,
    data = data,
    ts = os.time(),
  })

  local resp = http({
    url = url,
    method = "POST",
    headers = { ["content-type"] = "application/json" },
    body = payload,
  })
  if not resp or not resp.ok or not resp.status or resp.status >= 300 then
    error("notify trigger: webhook failed (" .. tostring(resp and resp.status) .. ")")
  end

  return {
    public = {},
    private = {
      ok = true,
      event = event,
      sent = true,
      status = resp.status,
    },
  }
end

return M
