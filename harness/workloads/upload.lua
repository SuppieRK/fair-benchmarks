local workers = 0
local window

local function fixtureFor(connection, sequence)
    return requests[window.cyclic_slot(connection, sequence, #requests)]
end

function setup(thread)
    workers = workers + 1
    thread:set("workerId", workers)
end

function init(args)
    window, args = dofile(args[2]).open(args, workerId)
    local manifest = assert(args[1], "pass the upload corpus path after the URL")
    assert(args[2] == "seeded-http-v2", "uploads require seeded templates")
    local directory = assert(manifest:match("^(.*)/[^/]+$"))
    requests = {}
    for line in io.lines(manifest) do
        local name, contentType, size, first, second = line:match("^([^\t]+)\t([^\t]+)\t(%d+)\t(%d+)\t(%d+)$")
        local payload = assert(io.open(directory .. "/" .. name, "rb"))
        local body = assert(payload:read("*a"))
        local request = wrk.format("POST", nil, {
            ["Content-Type"] = contentType,
            ["Accept-Encoding"] = "identity"
        }, body)
        local headerBytes = #request - #body
        first, second = headerBytes + tonumber(first), headerBytes + tonumber(second)
        requests[#requests + 1] = {
            size = assert(tonumber(size)),
            prefix = request:sub(1, first),
            middle = request:sub(first + 13, second),
            suffix = request:sub(second + 13)
        }
        payload:close()
    end
end

function request(connection, sequence)
    if sequence > 4294967295 then return nil end
    local fixture = fixtureFor(connection, sequence)
    local token = string.format("%04x%08x", connection, sequence)
    return fixture.prefix .. token .. fixture.middle .. token .. fixture.suffix
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    local size = fixtureFor(connection, sequence).size
    if status == 201 and window.headers(headers, duplicates, "application/json") then
        window:capture(connection, sequence, phase, latency_ns, body, size)
    else
        window:record(phase, false, latency_ns, #body, size)
    end
end

function window_failure(connection, sequence, phase, outcome)
    window:failure(phase, outcome, fixtureFor(connection, sequence).size)
end
