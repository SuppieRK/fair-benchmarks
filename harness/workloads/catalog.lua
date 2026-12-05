local workers = {}
local window

function setup(thread)
    table.insert(workers, thread)
    thread:set("workerId", #workers)
end

function init(args)
    if args[1] == "closed-window-v2" then
        window, args = dofile(args[2]).open(args, workerId)
    end
    local paths = assert(args[1], "pass the catalog request paths after the URL")
    local responsePath = assert(args[2], "pass the catalog response evidence path")
    sharded = args[3] == "sharded"
    if sharded then
        responsePath = responsePath .. "/" .. workerId .. ".responses"
    end
    if not window then
        responses = assert(io.open(responsePath, "ab"))
    end
    requests = {}
    for path in io.lines(paths) do
        requests[#requests + 1] = wrk.format("GET", path, {["Accept-Encoding"] = "identity"})
    end
    nextRequest = sharded and ((workerId - 1) * 8) % #requests + 1 or 1
    correct, incorrect = 0, 0
end

function request(connection, sequence)
    if window then
        return requests[window.cyclic_slot(connection, sequence, #requests)]
    end
    local payload = assert(requests[nextRequest], "catalog corpus exhausted before the window ended")
    nextRequest = sharded and nextRequest % #requests + 1 or nextRequest + 1
    return payload
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    if window then
        if status == 200 and window.headers(headers, duplicates, "application/json") then
            window:capture(connection, sequence, phase, latency_ns, body)
        else
            window:record(phase, false, latency_ns, #body)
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
    if status ~= 200 or cacheControl ~= "no-store" or encoding or body:find("\0", 1, true)
            or (contentType ~= "application/json" and contentType ~= "application/json;charset=utf-8") then
        incorrect = incorrect + 1
        return
    end
    -- One HTTP/1.1 connection preserves request order for the after-window comparison.
    assert(responses:write(body, "\0"))
    correct = correct + 1
end

function done()
    if workers[1]:get("closed_window_v2") then
        return
    end
    local captured, wrong = 0, 0
    local counts = {}
    for _, thread in ipairs(workers) do
        captured = captured + thread:get("correct")
        wrong = wrong + thread:get("incorrect")
        counts[#counts + 1] = thread:get("correct")
    end
    print(string.format("BENCH_VERIFY %d %d", captured, wrong))
    print("BENCH_WORKERS " .. table.concat(counts, " "))
end
