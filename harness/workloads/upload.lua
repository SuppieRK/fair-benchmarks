local workers = {}
local window
local seeded

local function fixtureFor(connection, sequence)
    local slot = seeded and window.cyclic_slot(connection, sequence, #requests) or window:shard_slot(connection, sequence)
    return requests[slot]
end

function setup(thread)
    table.insert(workers, thread)
    thread:set("workerId", #workers)
end

function init(args)
    if args[1] == "closed-window-v2" then
        window, args = dofile(args[2]).open(args, workerId)
    end
    local manifest = assert(args[1], "pass the upload corpus path after the URL")
    local responsePath = assert(args[2], "pass the response evidence path")
    seeded = args[3] == "seeded-http-v1"
    if args[3] == "sharded" then
        manifest = manifest .. "/" .. workerId .. "/corpus.tsv"
        responsePath = responsePath .. "/" .. workerId .. ".responses"
    end
    local directory = assert(manifest:match("^(.*)/[^/]+$"))
    if not window then
        responses = assert(io.open(responsePath, "ab"))
    end
    requests = {}
    for line in io.lines(manifest) do
        local name, contentType, size, first, second
        if seeded then
            name, contentType, size, first, second = line:match("^([^\t]+)\t([^\t]+)\t(%d+)\t(%d+)\t(%d+)$")
        else
            name, contentType, size = line:match("^([^\t]+)\t([^\t]+)\t[^\t]+\t(%d+)\t")
        end
        local payload = assert(io.open(directory .. "/" .. name, "rb"))
        local body = assert(payload:read("*a"))
        local request = wrk.format("POST", nil, {
            ["Content-Type"] = contentType,
            ["Accept-Encoding"] = "identity"
        }, body)
        local fixture = {size = assert(tonumber(size))}
        if seeded then
            local headerBytes = #request - #body
            first, second = headerBytes + tonumber(first), headerBytes + tonumber(second)
            fixture.prefix = request:sub(1, first)
            fixture.middle = request:sub(first + 13, second)
            fixture.suffix = request:sub(second + 13)
        else
            fixture.request = request
        end
        requests[#requests + 1] = fixture
        payload:close()
    end
    nextRequest, correct, incorrect = 1, 0, 0
end

function request(connection, sequence)
    if window then
        local fixture = fixtureFor(connection, sequence)
        if seeded then
            if sequence > 4294967295 then return nil end
            local token = string.format("%04x%08x", connection, sequence)
            return fixture.prefix .. token .. fixture.middle .. token .. fixture.suffix
        end
        return fixture and fixture.request
    end
    local payload = assert(requests[nextRequest], "upload corpus exhausted before the window ended")
    nextRequest = nextRequest + 1
    return payload.request
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    if window then
        local size = fixtureFor(connection, sequence).size
        if status == 201 and window.headers(headers, duplicates, "application/json") then
            window:capture(connection, sequence, phase, latency_ns, body, size)
        else
            window:record(phase, false, latency_ns, #body, size)
        end
        return
    end
    local contentType, cacheControl, encoding
    for name, value in pairs(headers) do
        name = name:lower()
        if name == "content-type" then
            contentType = value:lower():gsub("%s+", "")
        elseif name == "cache-control" then
            cacheControl = value:lower()
        elseif name == "content-encoding" then
            encoding = value
        end
    end
    if status ~= 201 or cacheControl ~= "no-store" or encoding or body:find("\0", 1, true)
            or (contentType ~= "application/json" and contentType ~= "application/json;charset=utf-8") then
        incorrect = incorrect + 1
        return
    end
    -- One HTTP/1.1 connection publishes receipts in fixture order for after-window validation.
    assert(responses:write(body, "\0"))
    correct = correct + 1
end

function window_failure(connection, sequence, phase, outcome)
    window:failure(phase, outcome, fixtureFor(connection, sequence).size)
end

function done()
    if workers[1]:get("closed_window_v2") then
        return
    end
    local acknowledged, wrong = 0, 0
    local counts = {}
    for _, thread in ipairs(workers) do
        acknowledged = acknowledged + thread:get("correct")
        wrong = wrong + thread:get("incorrect")
        counts[#counts + 1] = thread:get("correct")
    end
    print(string.format("BENCH_VERIFY %d %d", acknowledged, wrong))
    print("BENCH_WORKERS " .. table.concat(counts, " "))
end
