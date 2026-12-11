package.path = "/app/?.lua;" .. package.path

local cjson = require("cjson")
local socket = require("socket")
local x509 = require("ssl.x509")
local httpc_tls = require("httpc_tls")

local ROOT = "/tmp/luaworker-tls-test"
local SERVER_LOG = "/tmp/luaworker-tls-test-server.log"
local READY = ROOT .. "/ready.json"

local function shell_quote(value)
  return "'" .. tostring(value):gsub("'", "'\\''") .. "'"
end

local function read_file(path)
  local file = io.open(path, "rb")
  if not file then
    return nil
  end
  local content = file:read("*a")
  file:close()
  return content
end

local server_pipe = assert(io.popen(
  "python3 tests/tls_test_server.py --directory " .. shell_quote(ROOT)
    .. " >" .. shell_quote(SERVER_LOG) .. " 2>&1 & echo $!"
))
local server_pid = assert(tonumber(server_pipe:read("*l")))
server_pipe:close()

local ready
for _ = 1, 200 do
  local content = read_file(READY)
  if content then
    ready = cjson.decode(content)
    break
  end
  socket.sleep(0.05)
end
assert(ready, "TLS test server did not start: " .. tostring(read_file(SERVER_LOG)))

local function case(name, fn)
  fn()
  print("ok: " .. name)
end

local function url(label, host, path)
  local scheme = label == "http" and "http" or "https"
  return string.format("%s://%s:%d%s", scheme, host, ready.ports[label], path or "/")
end

local function run_client(target, options)
  options = options or {}
  local stderr_path = ROOT .. "/client.stderr"
  os.remove(stderr_path)
  local env = {
    "LUA_HTTP_BLOCK_PRIVATE=0",
    "LUA_HTTP_CAFILE=" .. shell_quote(options.cafile or ready.cafile),
    "LUA_HTTP_TLS_VERIFY=" .. shell_quote(options.verify or "1"),
  }
  local command = "env " .. table.concat(env, " ")
    .. " lua tests/tls_client.lua " .. shell_quote(target)
    .. " " .. shell_quote(options.internal and "internal" or "external")
    .. " " .. shell_quote(options.method or "GET")
    .. " " .. shell_quote(options.body or "")
    .. " " .. shell_quote(options.attempt_override and "attempt-override" or "")
    .. " 2>" .. shell_quote(stderr_path)
  local pipe = assert(io.popen(command))
  local output = pipe:read("*a")
  local ok, _, code = pipe:close()
  assert(ok and code == 0, "TLS client failed: " .. output .. " " .. tostring(read_file(stderr_path)))
  local decoded, response = pcall(cjson.decode, output)
  assert(decoded and type(response) == "table", "invalid TLS client response: " .. output)
  return response, read_file(stderr_path) or ""
end

local function events()
  local result = {}
  local content = read_file(ROOT .. "/events.jsonl")
  if not content then
    return result
  end
  for line in content:gmatch("[^\r\n]+") do
    result[#result + 1] = cjson.decode(line)
  end
  return result
end

local function request_count(label, path)
  local count = 0
  for _, event in ipairs(events()) do
    if event.type == "request" and event.server == label and (path == nil or event.path == path) then
      count = count + 1
    end
  end
  return count
end

local function load_cert(name)
  return assert(x509.load(assert(read_file(ROOT .. "/" .. name .. ".pem"))))
end

local function main()
  case("tls: SAN DNS and IP parsing, wildcard and CN policy", function()
    local good = load_cert("good")
    assert(httpc_tls.verify_hostname(good, "localhost"))
    assert(httpc_tls.verify_hostname(good, "LOCALHOST."))
    assert(httpc_tls.verify_hostname(good, "127.0.0.1"))
    assert(httpc_tls.verify_hostname(good, "::1"))
    assert(httpc_tls.verify_hostname(good, "0:0:0:0:0:0:0:1"))
    assert(not httpc_tls.verify_hostname(good, "127.0.0.2"))
    assert(not httpc_tls.verify_hostname(good, "999.0.0.1"))

    local wildcard = load_cert("wildcard")
    assert(httpc_tls.verify_hostname(wildcard, "api.example.test"))
    assert(httpc_tls.verify_hostname(wildcard, "API.EXAMPLE.TEST."))
    assert(not httpc_tls.verify_hostname(wildcard, "example.test"))
    assert(not httpc_tls.verify_hostname(wildcard, "a.api.example.test"))
    assert(not httpc_tls.verify_hostname(load_cert("partial-wildcard"), "www.example.test"))
    assert(not httpc_tls.verify_hostname(load_cert("broad-wildcard"), "example.test"))

    assert(httpc_tls.verify_hostname(load_cert("cn-only"), "localhost"))
    assert(not httpc_tls.verify_hostname(load_cert("cn-only"), "wrong.example.test"))
    assert(not httpc_tls.verify_hostname(load_cert("wrong"), "localhost"))
    assert(not httpc_tls.verify_hostname(load_cert("ip-as-dns"), "127.0.0.1"))
    assert(not httpc_tls.verify_hostname(load_cert("cn-ip"), "127.0.0.1"))
  end)

  case("tls: trusted CA and correct DNS SAN succeeds with SNI", function()
    local response = run_client(url("good", "localhost", "/secure"))
    assert(response.ok == true, tostring(response.error))
    assert(response.status == 200)
    local body = cjson.decode(response.body)
    assert(body.server == "good" and body.path == "/secure")
    assert(response.headers["x-test-server"] == "good")

    local saw_sni = false
    for _, event in ipairs(events()) do
      if event.type == "sni" and event.server == "good" and event.name == "localhost" then
        saw_sni = true
      end
    end
    assert(saw_sni, "SNI hostname was not sent")
  end)

  case("tls: trusted CA and correct IP SAN succeeds through internal_request", function()
    local response = run_client(url("good", "127.0.0.1", "/internal"), { internal = true })
    assert(response.ok == true, tostring(response.error))
    assert(response.status == 200)
    assert(cjson.decode(response.body).path == "/internal")
  end)

  case("tls: trusted CA with wrong SAN fails before HTTP request", function()
    local target = url("wrong", "localhost", "/must-not-arrive")
    local response = run_client(target)
    assert(response.ok == false)
    assert(tostring(response.error):find("hostname verification failed", 1, true), tostring(response.error))
    socket.sleep(0.1)
    assert(request_count("wrong", "/must-not-arrive") == 0, "HTTP request reached wrong-SAN server")
  end)

  case("tls: unknown CA is rejected and request fields cannot override TLS", function()
    local response = run_client(url("unknown", "localhost", "/unknown-ca"), { attempt_override = true })
    assert(response.ok == false)
    socket.sleep(0.1)
    assert(request_count("unknown", "/unknown-ca") == 0)
  end)

  case("tls: missing CA bundle fails closed", function()
    local response = run_client(url("good", "localhost", "/missing-ca"), {
      cafile = ROOT .. "/does-not-exist.pem",
    })
    assert(response.ok == false)
    socket.sleep(0.1)
    assert(request_count("good", "/missing-ca") == 0)
  end)

  case("tls: only exact LUA_HTTP_TLS_VERIFY=0 enables insecure mode with warning", function()
    local secure_response, secure_stderr = run_client(url("unknown", "localhost", "/still-secure"), {
      verify = "false",
    })
    assert(secure_response.ok == false)
    assert(not secure_stderr:find("LUA_HTTP_TLS_VERIFY=0", 1, true))

    local unknown_response, unknown_stderr = run_client(url("unknown", "localhost", "/insecure"), {
      verify = "0",
      cafile = ROOT .. "/does-not-exist.pem",
    })
    assert(unknown_response.ok == true, tostring(unknown_response.error))
    assert(unknown_stderr:find("WARNING: LUA_HTTP_TLS_VERIFY=0", 1, true), unknown_stderr)

    local wrong_response = run_client(url("wrong", "localhost", "/insecure-host"), { verify = "0" })
    assert(wrong_response.ok == true, tostring(wrong_response.error))
  end)

  case("tls: legacy CN-only certificate works only for DNS names", function()
    local response = run_client(url("cn-only", "localhost", "/cn-only"))
    assert(response.ok == true, tostring(response.error))
  end)

  case("http: plain HTTP regression including POST body and response contract", function()
    local response = run_client(url("http", "127.0.0.1", "/plain"), {
      internal = true,
      method = "POST",
      body = "ping",
      cafile = ROOT .. "/does-not-exist.pem",
    })
    assert(response.ok == true, tostring(response.error))
    assert(response.status == 200)
    assert(response.headers["x-test-server"] == "http")
    local body = cjson.decode(response.body)
    assert(body.method == "POST" and body.body == "ping" and body.path == "/plain")
  end)
end

local ok, err = xpcall(main, debug.traceback)
os.execute("kill -TERM " .. tostring(server_pid) .. " >/dev/null 2>&1")
if not ok then
  io.stderr:write(tostring(err) .. "\n")
  io.stderr:write("TLS server log:\n" .. tostring(read_file(SERVER_LOG)) .. "\n")
  os.exit(1)
end
print("ALL LUA HTTPC TLS TESTS PASSED")
