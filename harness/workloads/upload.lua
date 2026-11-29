local workers = {}

function setup(thread)
    table.insert(workers, thread)
end

function init(args)
    local manifest = assert(args[1], "pass the upload corpus path after the URL")
    local directory = assert(manifest:match("^(.*)/[^/]+$"))
    responses = assert(io.open(assert(args[2], "pass the response evidence path"), "ab"))
    requests = {}
    for line in io.lines(manifest) do
        local name, contentType = line:match("^([^\t]+)\t([^\t]+)\t")
        local payload = assert(io.open(directory .. "/" .. name, "rb"))
        requests[#requests + 1] = wrk.format("POST", nil, {
            ["Content-Type"] = contentType,
            ["Accept-Encoding"] = "identity"
        }, payload:read("*a"))
        payload:close()
    end
    nextRequest, correct, incorrect = 1, 0, 0
end

function request()
    local payload = assert(requests[nextRequest], "upload corpus exhausted before the window ended")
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
    if status ~= 201 or cacheControl ~= "no-store" or encoding or body:find("\0", 1, true)
            or (contentType ~= "application/json" and contentType ~= "application/json;charset=utf-8") then
        incorrect = incorrect + 1
        return
    end
    -- One HTTP/1.1 connection publishes receipts in fixture order. Bash checks their bodies and files.
    assert(responses:write(body, "\0"))
    correct = correct + 1
end

function done()
    local acknowledged, wrong = 0, 0
    for _, thread in ipairs(workers) do
        acknowledged = acknowledged + thread:get("correct")
        wrong = wrong + thread:get("incorrect")
    end
    print(string.format("BENCH_VERIFY %d %d", acknowledged, wrong))
end
