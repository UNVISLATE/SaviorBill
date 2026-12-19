-- Юнит-тесты M.lint / M.run_script_sandbox (handlers.lua).
-- Гоняются при сборке образа: падение теста роняет сборку (см. Dockerfile).

package.path = "/app/?.lua;" .. package.path
local handlers = require("handlers")
local sbox = require("sbox")
local socket = require("socket")

local function case(name, fn)
  fn()
  print("ok: " .. name)
end

case("lint: валидный скрипт проходит без ошибок", function()
  local res = handlers.lint({
    code = "return { handle = function(ctx) return { public = {} } end }",
  })
  assert(res.ok == true, "ожидался ok=true: " .. tostring(res.error))
end)

case("lint: синтаксическая ошибка возвращается, а не падает исключением", function()
  local res = handlers.lint({ code = "this is not lua(" })
  assert(res.ok == false, "ожидался ok=false")
  assert(res.error and #res.error > 0, "ожидалось сообщение об ошибке")
end)

case("lint: скрипт без handle() отклоняется", function()
  local res = handlers.lint({ code = "return { foo = 1 }" })
  assert(res.ok == false, "скрипт без handle должен быть отклонён")
end)

case("lint: бесконечный цикл при загрузке модуля прерывается лимитом инструкций", function()
  local res = handlers.lint({
    code = "while true do end return { handle = function(ctx) return { public = {} } end }",
  })
  assert(res.ok == false, "lint должен прерывать бесконечный цикл")
  assert(tostring(res.error):find("инструкц"), "ожидалась ошибка лимита: " .. tostring(res.error))
end)

case("lint: http helpers доступны при компиляции-проверке", function()
  local res = handlers.lint({
    code = [[
      return { handle = function(ctx)
        local encoded = http.urlencode({ a = "1" })
        return { public = { s = encoded } }
      end }
    ]],
  })
  assert(res.ok == true, "lint должен поддерживать helpers")
end)

case("run_script_sandbox: возвращает public/private без внешних вызовов", function()
  local res = handlers.run_script_sandbox({
    code = "return { handle = function(ctx) return { public = { x = ctx.n + 1 } } end }",
    ctx = { n = 41 },
  })
  assert(res.public.x == 42, "public.x должен быть 42")
end)

case("run_script_sandbox: http-вызов из скрипта подавляется, а не бьёт наружу", function()
  local res = handlers.run_script_sandbox({
    code = [[
      return { handle = function(ctx)
        local r = http({ url = "http://example.com" })
        return { public = { blocked = (r.error ~= nil) } }
      end }
    ]],
    ctx = {},
  })
  assert(res.public.blocked == true, "http должен быть заглушен в песочнице")
end)

case("run_script_sandbox: billing доступен в песочнице с методами", function()
  local res = handlers.run_script_sandbox({
    code = [[
      return { handle = function(ctx)
        return {
          public = {
            has_billing = (billing ~= nil),
            has_import_keys = (billing and type(billing.import_keys) == "function"),
            has_send_email = (billing and type(billing.send_email) == "function"),
          }
        }
      end }
    ]],
    ctx = {},
  })
  assert(res.public.has_billing == true, "billing должен существовать в песочнице")
  assert(res.public.has_import_keys == true, "billing.import_keys должен быть функцией")
  assert(res.public.has_send_email == true, "billing.send_email должен быть функцией")
end)

case("run_script_sandbox: urlencode и parse_form доступны через http и crypto", function()
  local res = handlers.run_script_sandbox({
    code = [[
      return { handle = function(ctx)
        local data = { id = "100", title = "Тест Оплата", fee = "0.5" }
        local qs = http.urlencode(data)
        local parsed = http.parse_form(qs)
        local c_enc = crypto.url_encode("hello world!")
        local c_dec = crypto.url_decode(c_enc)
        return {
          public = {
            qs = qs,
            parsed_title = parsed.title,
            c_dec = c_dec,
          }
        }
      end }
    ]],
    ctx = {},
  })
  assert(res.public.parsed_title == "Тест Оплата", "parse_form должен возвращать русские строки")
  assert(res.public.c_dec == "hello world!", "crypto.url_decode должен декодировать")
end)

case("run_script_sandbox: логи и диагностика сохраняются при ошибке", function()
  local res = handlers.run_script_sandbox({
    code = [[
      return { handle = function(ctx)
        log.info("before boom")
        local acc = 0
        for i = 1, 3 do acc = acc + i end
        error("boom-test")
      end }
    ]],
    ctx = {
      safe = "visible",
      secret = "top-secret",
      nested = { password = "p", token = "t", ok = "yes" },
    },
  }, { cid = "cid-error-1" })
  assert(res.__error == true, "ожидалась ошибка")
  assert(tostring(res.error):find("boom%-test"), "текст ошибки: " .. tostring(res.error))
  assert(#res.logs >= 1, "лог должен сохраниться при ошибке")
  local d = res.diagnostics
  assert(type(d) == "table", "диагностика должна быть таблицей")
  assert(d.format == "A", "формат дампа A")
  assert(d.reason == "error", "reason=error: " .. tostring(d.reason))
  assert(d.cid == "cid-error-1", "cid в дампе")
  assert(d.peak_memory_kb > 0, "peak_memory_kb")
  assert(type(d.stack) == "table" and type(d.stack.traceback) == "string" and #d.stack.traceback > 0, "traceback")
  assert(d.ctx.safe == "visible", "безопасный ctx сохранён")
  assert(d.ctx.secret == "***", "secret замаскирован")
  assert(d.ctx.nested.password == "***" and d.ctx.nested.token == "***", "вложенные секреты замаскированы")
  assert(d.ctx.nested.ok == "yes", "несекретное поле сохранено")
  assert(#d.logs >= 1, "логи в дампе")
end)

case("run_script_sandbox: чанк кэшируется, но окружение изолировано на запуск", function()
  local code = [[
    local local_counter = 0
    return { handle = function(ctx)
      local_counter = local_counter + 1
      global_counter = (global_counter or 0) + 1
      return { public = { local_n = local_counter, global_n = global_counter } }
    end }
  ]]
  local r1 = handlers.run_script_sandbox({ code = code, ctx = {} })
  local r2 = handlers.run_script_sandbox({ code = code, ctx = {} })
  assert(r1.public.local_n == 1 and r1.public.global_n == 1, "первый запуск")
  assert(r2.public.local_n == 1 and r2.public.global_n == 1, "второй запуск изолирован")
end)

case("run_script_sandbox: deadline прерывает вечный цикл и даёт timeout-дамп", function()
  sbox.set_deadline(socket.gettime() + 0.05)
  local ok, res = pcall(handlers.run_script_sandbox, {
    code = "return { handle = function(ctx) while true do end end }",
    ctx = {},
  }, { cid = "cid-timeout" })
  sbox.set_deadline(nil)
  assert(ok, "run_script_sandbox не должен бросать исключение: " .. tostring(res))
  assert(res.__error == true, "ожидалась timeout-ошибка")
  assert(res.reason == "timeout", "reason=timeout: " .. tostring(res.reason))
  assert(res.diagnostics and res.diagnostics.format == "A", "timeout-диагностика")
  assert(res.diagnostics.reason == "error", "reason дампа error/timeout в деталях")
end)

case("run_script_sandbox: порог памяти прерывает скрипт и даёт дамп A", function()
  sbox.set_memory_limit_mb(0.5)
  local ok, res = pcall(handlers.run_script_sandbox, {
    code = [[
      return { handle = function(ctx)
        local t = {}
        for i = 1, 200000 do t[i] = tostring(i) .. "-payload-string" end
        return { public = { n = #t } }
      end }
    ]],
    ctx = { api_key = "hidden" },
  }, { cid = "cid-memory" })
  sbox.set_memory_limit_mb(nil)
  assert(ok, "run_script_sandbox не должен бросать исключение: " .. tostring(res))
  assert(res.__error == true, "ожидалась ошибка памяти")
  assert(res.reason == "memory_threshold", "reason=memory_threshold: " .. tostring(res.reason))
  local d = res.diagnostics
  assert(d and d.reason == "memory_threshold", "reason дампа memory_threshold")
  assert(d.memory_delta_kb >= 512, "delta памяти >= порога: " .. tostring(d.memory_delta_kb))
  assert(d.ctx.api_key == "***", "api_key замаскирован")
  assert(tostring(res.error):find("порог памяти"), "текст ошибки памяти")
end)

case("run_script: числовые script_id/version без sha не дают invalid cache_key", function()
  local res = handlers.run_script({
    script = "missing/no_such_script.lua",
    script_id = 68,
    script_version = 1,
    ctx = {},
  }, { cid = "cid-artifact" })
  assert(res.__error == true, "ожидалась ошибка отсутствующего файла")
  local err = tostring(res.error)
  assert(not err:find("invalid cache_key", 1, true), "cache_key не должен быть невалидным: " .. err)
  assert(not err:find("missing script_id", 1, true), "id/version должны распознаваться: " .. err)
end)

case("make_cache возвращает функцию закрытия соединения", function()
  local api, close = sbox.make_cache()
  assert(type(api) == "table" and type(api.get) == "function", "cache api")
  assert(type(close) == "function", "close fn")
  close()
end)

print("ALL LUA HANDLERS TESTS PASSED")
