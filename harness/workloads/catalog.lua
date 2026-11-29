local workers = {}

function setup(thread)
    table.insert(workers, thread)
end

function init(args)
    local paths = assert(args[1], "pass the catalog request paths after the URL")
    responses = assert(io.open(assert(args[2], "pass the catalog response evidence path"), "ab"))
    requests = {}
    for path in io.lines(paths) do
        requests[#requests + 1] = wrk.format("GET", path, {["Accept-Encoding"] = "identity"})
    end
    nextRequest, correct, incorrect = 1, 0, 0
end

function request()
    local payload = assert(requests[nextRequest], "catalog corpus exhausted before the window ended")
    nextRequest = nextRequest + 1
    return payload
end

function response(status, headers, body)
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
    -- The one HTTP/1.1 connection preserves request order. Bash compares all page bodies after the window.
    assert(responses:write(body, "\0"))
    correct = correct + 1
end

function done()
    local captured, wrong = 0, 0
    for _, thread in ipairs(workers) do
        captured = captured + thread:get("correct")
        wrong = wrong + thread:get("incorrect")
    end
    print(string.format("BENCH_VERIFY %d %d", captured, wrong))
end
