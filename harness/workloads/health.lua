local workers = 0
local window

function setup(thread)
    workers = workers + 1
    thread:set("workerId", workers)
end

function init(args)
    window = dofile(args[2]).open(args, workerId)
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    local valid = status == 200 and body == "ok\n" and window.headers(headers, duplicates, "text/plain;charset=utf-8")
    window:record(phase, valid, latency_ns, #body)
end
