local workers = 0
local window

function setup(thread)
    workers = workers + 1
    thread:set("workerId", workers)
end

local function read_requests(file)
    local result = {}
    for path in io.lines(file) do
        result[#result + 1] = wrk.format("GET", path, {["Accept-Encoding"] = "identity"})
    end
    return result
end

function init(args)
    window, args = dofile(args[2]).open(args, workerId)
    requests = read_requests(assert(args[1], "pass the catalog request paths after the URL"))
    warmup = args[2] and read_requests(args[2]) or requests
end

function request(connection, sequence)
    local source = sequence >= 2147483648 and warmup or requests
    return source[window.cyclic_slot(connection, sequence, #source)]
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    if status == 200 and window.headers(headers, duplicates, "application/json") then
        window:capture(connection, sequence, phase, latency_ns, body)
    else
        window:record(phase, false, latency_ns, #body)
    end
end
