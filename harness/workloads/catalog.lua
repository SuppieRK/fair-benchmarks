local workers = 0
local window

function setup(thread)
    workers = workers + 1
    thread:set("workerId", workers)
end

function init(args)
    window, args = dofile(args[2]).open(args, workerId)
    local paths = assert(args[1], "pass the catalog request paths after the URL")
    requests = {}
    for path in io.lines(paths) do
        requests[#requests + 1] = wrk.format("GET", path, {["Accept-Encoding"] = "identity"})
    end
end

function request(connection, sequence)
    return requests[window.cyclic_slot(connection, sequence, #requests)]
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    if status == 200 and window.headers(headers, duplicates, "application/json") then
        window:capture(connection, sequence, phase, latency_ns, body)
    else
        window:record(phase, false, latency_ns, #body)
    end
end
