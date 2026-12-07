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
    local manifest = assert(args[1], "pass the download corpus path after the URL")
    sharded = args[3] == "sharded"
    local directory = assert(manifest:match("^(.*)/[^/]+$"))
    corpus = {}
    for line in io.lines(manifest) do
        local name, size = line:match("^([a-z0-9.-]+)\t([0-9]+)\t")
        local file = assert(io.open(directory .. "/files/" .. name, "rb"))
        local body = file:read("*a")
        file:close()
        assert(#body == tonumber(size), "download fixture has unexpected length")
        corpus[#corpus + 1] = {
            request = wrk.format("GET", "/files/" .. name, {["Accept-Encoding"] = "identity"}),
            body = body
        }
    end
    if sharded then
        corpus[#corpus] = nil -- The fixed-run manifest ends with one reserve row.
    end
    nextRequest = sharded and ((workerId - 1) * 8) % #corpus + 1 or 1
    nextResponse, correct, incorrect, fileBytes = nextRequest, 0, 0, 0
end

function request(connection, sequence)
    if window then
        return corpus[window.cyclic_slot(connection, sequence, #corpus)].request
    end
    local fixture = assert(corpus[nextRequest], "download corpus exhausted before the window ended")
    nextRequest = sharded and nextRequest % #corpus + 1 or nextRequest + 1
    return fixture.request
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    if window then
        local fixture = corpus[window.cyclic_slot(connection, sequence, #corpus)]
        local valid, length, transfer = window.headers(headers, duplicates, "application/octet-stream")
        valid = valid and status == 200 and not transfer and body == fixture.body and length == tostring(#body)
        window:record(phase, valid, latency_ns, #body, #fixture.body)
        if phase == "drain" then
            -- A closed connection can have only its final request in the drain.
            local path = window.path .. "/worker-" .. workerId .. ".drain.tsv"
            local file = assert(io.open(path, "ab"))
            assert(file:write(connection, "\t", sequence, "\n"))
            assert(file:close())
        end
        return
    end
    -- One HTTP/1.1 connection preserves the order of completed responses.
    local fixture = corpus[nextResponse]
    nextResponse = sharded and nextResponse % #corpus + 1 or nextResponse + 1
    local contentType, contentLength, cacheControl, encoding, transferEncoding
    for name, value in pairs(headers) do
        name = name:lower()
        if name == "content-type" then
            contentType = value:lower()
        elseif name == "content-length" then
            contentLength = value
        elseif name == "cache-control" then
            cacheControl = value:lower()
        elseif name == "content-encoding" then
            encoding = value
        elseif name == "transfer-encoding" then
            transferEncoding = value
        end
    end
    if status == 200 and fixture and body == fixture.body and contentLength == tostring(#fixture.body)
            and contentType == "application/octet-stream" and cacheControl == "no-store"
            and encoding == nil and transferEncoding == nil then
        correct = correct + 1
        fileBytes = fileBytes + #body
    else
        incorrect = incorrect + 1
        if incorrect == 1 then
            print(string.format("Wrong download response %d: status=%d bytes=%d length=%s type=%s cache=%s encoding=%s transfer=%s",
                nextResponse - 1, status, #body, tostring(contentLength), tostring(contentType), tostring(cacheControl),
                tostring(encoding), tostring(transferEncoding)))
        end
    end
end

function window_failure(connection, sequence, phase, outcome)
    window:failure(phase, outcome, #corpus[window.cyclic_slot(connection, sequence, #corpus)].body)
end

function done()
    if workers[1]:get("closed_window_v2") then
        return
    end
    local verified, wrong, bytes = 0, 0, 0
    for _, thread in ipairs(workers) do
        verified = verified + thread:get("correct")
        wrong = wrong + thread:get("incorrect")
        bytes = bytes + thread:get("fileBytes")
    end
    print(string.format("BENCH_VERIFY %d %d", verified, wrong))
    print(string.format("BENCH_BYTES %d", bytes))
end
