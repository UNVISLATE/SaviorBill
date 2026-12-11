-- TLS-коннектор LuaSec с обязательной проверкой имени хоста до отправки HTTP.

local socket = require("socket")
local https = require("ssl.https")

local M = {}

local TLS_OPTIONS = { "all", "no_sslv2", "no_sslv3", "no_tlsv1" }

local function normalize_ipv4(host)
  local a, b, c, d = host:match("^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
  if not a then
    return nil
  end
  local octets = { a, b, c, d }
  local normalized = {}
  for i, octet in ipairs(octets) do
    if (#octet > 1 and octet:sub(1, 1) == "0") or #octet > 3 then
      return nil, true
    end
    local value = tonumber(octet)
    if value > 255 then
      return nil, true
    end
    normalized[i] = tostring(value)
  end
  return table.concat(normalized, ".")
end

local function normalize_ip(host)
  if host:find(":", 1, true) then
    if host:find("%%") or not socket.dns or not socket.dns.getaddrinfo then
      return nil, true
    end
    local infos = socket.dns.getaddrinfo(host)
    if type(infos) == "table" then
      for _, info in ipairs(infos) do
        if type(info) == "table" and info.family == "inet6" and type(info.addr) == "string" then
          return info.addr:lower()
        end
      end
    end
    return nil, true
  end

  local ipv4, invalid_ipv4 = normalize_ipv4(host)
  if ipv4 or invalid_ipv4 then
    return ipv4, invalid_ipv4
  end
  if host:match("^[%d%.]+$") or host:match("^0[xX][0-9a-fA-F]+$") then
    return nil, true
  end
  return nil
end

local function normalize_dns(host)
  if type(host) ~= "string" or host == "" or host:find("%z") then
    return nil
  end
  host = host:lower():gsub("%.$", "")
  if host == "" or #host > 253 then
    return nil
  end
  local labels = 0
  for label in (host .. "."):gmatch("(.-)%.") do
    labels = labels + 1
    local valid_label = label:match("^[a-z0-9]$")
      or label:match("^[a-z0-9][a-z0-9-]*[a-z0-9]$")
    if #label == 0 or #label > 63 or not valid_label then
      return nil
    end
  end
  return host, labels
end

local function dns_matches(pattern, host)
  if type(pattern) ~= "string" or pattern:find("%z") then
    return false
  end
  pattern = pattern:lower():gsub("%.$", "")
  local normalized_host = normalize_dns(host)
  if not normalized_host then
    return false
  end

  if pattern:sub(1, 2) == "*." then
    local suffix, suffix_labels = normalize_dns(pattern:sub(3))
    if not suffix or suffix_labels < 2 then
      return false
    end
    local prefix = normalized_host:sub(1, #normalized_host - #suffix)
    local first_label = prefix:sub(1, -2)
    return normalized_host:sub(-#suffix) == suffix
      and prefix:sub(-1) == "."
      and first_label ~= ""
      and not first_label:find(".", 1, true)
  end

  if pattern:find("*", 1, true) then
    return false
  end
  local normalized_pattern = normalize_dns(pattern)
  return normalized_pattern ~= nil and normalized_pattern == normalized_host
end

local function certificate_names(cert)
  local ok_ext, extensions = pcall(cert.extensions, cert)
  if not ok_ext or type(extensions) ~= "table" then
    return nil
  end

  local names = { dns = {}, ip = {}, has_dns_san = false }
  local san = extensions["2.5.29.17"]
  if type(san) == "table" then
    if type(san.dNSName) == "table" then
      names.has_dns_san = true
      for _, value in ipairs(san.dNSName) do
        names.dns[#names.dns + 1] = value
      end
    end
    if type(san.iPAddress) == "table" then
      for _, value in ipairs(san.iPAddress) do
        names.ip[#names.ip + 1] = value
      end
    end
  end

  local ok_subject, subject = pcall(cert.subject, cert)
  if not ok_subject or type(subject) ~= "table" then
    return nil
  end
  names.cn = {}
  for _, entry in ipairs(subject) do
    if type(entry) == "table" and entry.oid == "2.5.4.3" then
      names.cn[#names.cn + 1] = entry.value
    end
  end
  return names
end

function M.verify_hostname(cert, host)
  if type(host) ~= "string" or host == "" then
    return false
  end
  host = host:gsub("^%[", ""):gsub("%]$", "")
  local names = certificate_names(cert)
  if not names then
    return false
  end

  local ip, invalid_ip = normalize_ip(host)
  if ip or invalid_ip then
    if not ip then
      return false
    end
    for _, candidate in ipairs(names.ip) do
      if type(candidate) == "string" then
        local candidate_ip, invalid_candidate = normalize_ip(candidate)
        if candidate_ip and not invalid_candidate and candidate_ip == ip then
          return true
        end
      end
    end
    return false
  end

  for _, candidate in ipairs(names.dns) do
    if dns_matches(candidate, host) then
      return true
    end
  end
  if names.has_dns_san then
    return false
  end
  for _, candidate in ipairs(names.cn) do
    if dns_matches(candidate, host) then
      return true
    end
  end
  return false
end

local function tls_params(verify, cafile)
  return {
    mode = "client",
    protocol = "any",
    options = TLS_OPTIONS,
    verify = verify,
    cafile = cafile,
  }
end

local function insecure_create()
  return https.tcp(tls_params("none"))
end

local function secure_create(cafile)
  local create = https.tcp(tls_params("peer", cafile))
  return function()
    local conn = create()
    local connect = conn.connect
    function conn:connect(host, port)
      local result = table.pack(connect(self, host, port))
      if not result[1] then
        return table.unpack(result, 1, result.n)
      end

      local cert_ok, cert = pcall(self.sock.getpeercertificate, self.sock)
      if not cert_ok or not cert then
        self.sock:close()
        return nil, "tls: peer certificate unavailable"
      end
      local verify_ok, verified = pcall(M.verify_hostname, cert, host)
      if not verify_ok or not verified then
        self.sock:close()
        return nil, "tls: hostname verification failed"
      end
      return table.unpack(result, 1, result.n)
    end
    return conn
  end
end

function M.create(verify, cafile)
  if verify then
    return secure_create(cafile)
  end
  return insecure_create()
end

return M
