local workers = 0
local window

function setup(thread)
    workers = workers + 1
    thread:set("workerId", workers)
end

function init(args)
    window, args = dofile(args[2]).open(args, workerId)
    local manifest = assert(args[1], "pass the download corpus path after the URL")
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
    corpus[#corpus] = nil -- The last fixture is reserved for verification.
end

function request(connection, sequence)
    return corpus[window.cyclic_slot(connection, sequence, #corpus)].request
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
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
end

function window_failure(connection, sequence, phase, outcome)
    window:failure(phase, outcome, #corpus[window.cyclic_slot(connection, sequence, #corpus)].body)
end
