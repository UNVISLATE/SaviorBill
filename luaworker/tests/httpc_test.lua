-- Юнит-тесты httpc.lua (таймауты, urlencode, parse_form).

package.path = "/app/?.lua;" .. package.path
local socket_http = require("socket.http")
local httpc = require("httpc")

local function case(name, fn)
  fn()
  print("ok: " .. name)
end

case("httpc: urlencode таблицы и строки", function()
  local s = httpc.urlencode("привет world")
  assert(s:find("world"), "строка должна быть закодирована")
  assert(httpc.urldecode(s) == "привет world", "urldecode должен восстановить строку")

  local tbl = { foo = "bar", n = 123, space = "a b" }
  local qs = httpc.urlencode(tbl)
  assert(qs:find("foo=bar"), "query string должен содержать foo=bar")
  assert(qs:find("n=123"), "query string должен содержать n=123")
  assert(qs:find("space=a%%20b") or qs:find("space=a%+b"), "query string должен кодировать пробел")

  local parsed = httpc.parse_form(qs)
  assert(parsed.foo == "bar", "parsed.foo должен быть bar")
  assert(parsed.n == "123", "parsed.n должен быть 123")
  assert(parsed.space == "a b", "parsed.space должен быть 'a b'")
end)

case("httpc: кастомный таймаут отрабатывает быстро при недоступном хосте", function()
  local t0 = os.clock()
  local res = httpc.request({
    url = "http://192.0.2.1:81", -- RFC 5737 TEST-NET-1 (non-routable, drops packets)
    timeout = 1,
  })
  local dt = os.clock() - t0
  assert(res.ok == false, "запрос должен завершиться с ошибкой")
  assert(res.error == "timeout" or res.status == "timeout", "ошибка должна быть timeout")
  assert(dt < 3, "таймаут должен сработать за ~1-2 сек, а не висеть минуту: " .. tostring(dt))
end)

case("httpc: входная таблица headers не мутируется и Content-Length case-insensitive", function()
  local orig_headers = { ["Content-Length"] = "4", ["X-Test"] = "1" }
  local res = httpc.request({
    url = "http://192.0.2.1:81",
    method = "POST",
    headers = orig_headers,
    body = "abcd",
    timeout = 1,
  })
  assert(res.ok == false)
  assert(orig_headers["content-length"] == nil, "входная таблица headers не должна мутироваться")
  assert(orig_headers["Content-Length"] == "4", "существующий Content-Length должен сохраниться")
end)

case("httpc: HTTP 4xx/5xx возвращается как ошибка (ok=false)", function()
  local original_request = socket_http.request
  socket_http.request = function(req)
    req.sink('{"detail":"not found"}')
    return 1, 404, {}, "Not Found"
  end
  local ok, res = pcall(httpc.internal_request, { url = "http://example.test/missing" })
  socket_http.request = original_request

  assert(ok, tostring(res))
  assert(res.ok == false, "404 должен быть ok=false")
  assert(tonumber(res.status) == 404, "status должен сохраниться")
  assert(res.body:find("not found"), "тело ответа должно сохраниться для диагностики")
end)

case("httpc: HTTPS без явного порта использует 443", function()
  local original_request = socket_http.request
  local captured
  socket_http.request = function(req)
    captured = req
    return 1, 200, {}, "OK"
  end
  local ok, res = pcall(httpc.internal_request, { url = "https://example.test/secure?x=1" })
  socket_http.request = original_request

  assert(ok, tostring(res))
  assert(res.ok == true)
  assert(captured.url:match("^https://example%.test:443/secure%?x=1$"), captured.url)
  assert(type(captured.create) == "function")
end)

case("httpc: HTTPS сохраняет запрет proxy из ssl.https", function()
  local original_proxy = socket_http.PROXY
  socket_http.PROXY = "http://proxy.example.test:8080"
  local ok, res = pcall(httpc.internal_request, { url = "https://example.test/secure" })
  socket_http.PROXY = original_proxy

  assert(ok, tostring(res))
  assert(res.ok == false)
  assert(res.error == "proxy not supported")
end)

case("httpc: malformed HTTPS URL возвращает ошибку результата, а не исключение", function()
  local ok, res = pcall(httpc.internal_request, { url = "https://" })

  assert(ok, tostring(res))
  assert(res.ok == false)
  assert(type(res.error) == "string")
end)

print("ALL LUA HTTPC TESTS PASSED")
