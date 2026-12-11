package.path = "/app/?.lua;" .. package.path

local cjson = require("cjson")
local httpc = require("httpc")

local request = {
  url = assert(arg[1], "URL is required"),
  method = arg[3] or "GET",
  body = arg[4] or "",
  timeout = 3,
}
if arg[5] == "attempt-override" then
  request.verify = "none"
  request.tls_verify = false
  request.cafile = "/tmp/luaworker-tls-test/unknown-ca.pem"
end
local call = arg[2] == "internal" and httpc.internal_request or httpc.request
local response = call(request)
io.write(cjson.encode(response))
