-- Интеграционный fixture: пишет логи и падает для проверки диагностики LuaWorker.
local M = {}

function M.handle(ctx)
  log.info("integration-script-log")
  log.warn("integration-warning-line")
  error("boom-integration")
end

return M
