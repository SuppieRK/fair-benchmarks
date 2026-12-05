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
    correct = 0
    incorrect = 0
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    if window then
        local valid = status == 200 and body == "ok\n" and window.headers(headers, duplicates, "text/plain;charset=utf-8")
        window:record(phase, valid, latency_ns, #body)
        return
    end
    local contentType, cacheControl, encoding
    for name, value in pairs(headers) do
        local header = name:lower()
        if header == "content-type" then
            contentType = value:lower():gsub("%s+", "")
        elseif header == "cache-control" then
            cacheControl = value:lower()
        elseif header == "content-encoding" then
            encoding = value
        end
    end
    if status == 200 and body == "ok\n" and contentType == "text/plain;charset=utf-8"
            and cacheControl == "no-store" and encoding == nil then
        correct = correct + 1
    else
        incorrect = incorrect + 1
    end
end

function done()
    if workers[1]:get("closed_window_v2") then
        return
    end
    local verified, wrong = 0, 0
    for _, thread in ipairs(workers) do
        verified = verified + thread:get("correct")
        wrong = wrong + thread:get("incorrect")
    end
    print(string.format("BENCH_VERIFY %d %d", verified, wrong))
end
