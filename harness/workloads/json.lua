local workers = {}
local window
local seedA, seedB

-- A decimal ID reserves its residue modulo eight for the event's position.
-- Lua numbers represent each intermediate exactly across the 32-bit sequence range.
local function eventValues(connection, sequence)
    local modulus = 134217728
    local low = sequence % modulus
    local high = math.floor(sequence / modulus)
    local first = 1000000001 + 8 * ((low * 65537 + connection + seedA) % modulus)
    local second = 1000000002 + 8 * ((high * 65536 + connection + seedB) % modulus)
    local duration = 10000 + ((sequence % 50000) * 251 + connection + seedB) % 50000
    return first, second, duration
end

local function eventFragments(request)
    local _, first = assert(request:find('"id":1000000001', 1, true))
    local _, duration = assert(request:find('"durationMs":10000', first, true))
    local _, second = assert(request:find('"id":1000000002', duration, true))
    return {request:sub(1, first - 10), request:sub(first + 1, duration - 5),
        request:sub(duration + 1, second - 10), request:sub(second + 1)}
end
local keys = {accepted = true, clicks = true, durationMsTotal = true, idSum = true, noteBytes = true}

-- Every permitted key contains only ASCII letters. Decode only escapes that can name one.
local function escapedLetter(hex)
    local code = tonumber(hex, 16)
    if (code >= 65 and code <= 90) or (code >= 97 and code <= 122) then
        return string.char(code)
    end
end

local function parseAnswer(body)
    local remaining = body:match("^[ \t\r\n]*{(.*)}[ \t\r\n]*$")
    if not remaining then
        return nil
    end
    local fields = {}
    for i = 1, 5 do
        local key, sign, value, rest = remaining:match('^[ \t\r\n]*"([A-Za-z0-9\\]+)"[ \t\r\n]*:[ \t\r\n]*(%-?)(%d+)[ \t\r\n]*(.*)$')
        if key and not keys[key] then
            key = key:gsub('\\u(%x%x%x%x)', escapedLetter)
        end
        if not key or not keys[key] or fields[key] or (#value > 1 and value:sub(1, 1) == "0") then
            return nil
        end
        local number = tonumber(value)
        fields[key] = sign == "-" and -number or number
        if i < 5 then
            if rest:sub(1, 1) ~= "," then
                return nil
            end
            remaining = rest:sub(2)
        elseif rest ~= "" then
            return nil
        end
    end
    return fields
end


local function matches(actual, expected)
    if not actual or not expected then
        return false
    end
    for key in pairs(keys) do
        if actual[key] ~= expected[key] then
            return false
        end
    end
    return true
end

function setup(thread)
    table.insert(workers, thread)
    thread:set("workerId", #workers)
end

function init(args)
    if args[1] == "closed-window-v2" then
        window, args = dofile(args[2]).open(args, workerId)
    end
    corpus = {}
    local path = assert(args[1], "pass the JSON corpus path after the URL")
    if args[2] == "seeded-http-v1" then
        local seed = assert(args[3])
        seedA, seedB = tonumber(seed:sub(1, 8), 16), tonumber(seed:sub(9, 16), 16)
    end
    sharded = args[2] == "sharded"
    if sharded then
        path = path .. "/" .. workerId .. ".tsv"
    end
    for line in io.lines(path) do
        local body, expected = line:match("^([^\t]+)\t([^\t]+)$")
        local request = wrk.format("POST", nil, {["Content-Type"] = "application/json", ["Accept-Encoding"] = "identity"}, body)
        table.insert(corpus, {
            request = not seedA and request or nil,
            fragments = seedA and eventFragments(request) or nil,
            body_bytes = #body,
            answer = assert(parseAnswer(expected), "malformed expected JSON answer")
        })
    end
    assert(#corpus > 1, "JSON corpus needs varied requests")
    pending, nextRequest, nextResponse = {}, 1, 1
    lastMatched = 0
    correct, incorrect = 0, 0
end

-- The closed-window hook maps each connection and sequence to a request fixture.
-- The legacy hook correlates ordered replies or unique receipt IDs.
function request(connection, sequence)
    if seedA then
        if sequence > 4294967295 then return nil end
        local f = corpus[window.cyclic_slot(connection, sequence, #corpus)].fragments
        local first, second, duration = eventValues(connection, sequence)
        return f[1] .. first .. f[2] .. duration .. f[3] .. second .. f[4]
    end
    if window then
        local fixture = corpus[window:shard_slot(connection, sequence)]
        return fixture and fixture.request
    end
    local fixture = assert(corpus[nextRequest], "JSON corpus exhausted before the window ended")
    local key = sharded and fixture.answer.idSum or nextRequest
    assert(not pending[key], "request correlation key reused")
    pending[key] = sharded and {answer = fixture.answer, sequence = nextRequest} or fixture.answer
    nextRequest = nextRequest + 1
    return fixture.request
end

function response(status, headers, body, connection, sequence, phase, latency_ns, duplicates)
    if window then
        local slot = seedA and window.cyclic_slot(connection, sequence, #corpus) or window:shard_slot(connection, sequence)
        local fixture = corpus[slot]
        local actual = parseAnswer(body)
        if seedA and actual then
            local first, second, duration = eventValues(connection, sequence)
            actual.idSum = actual.idSum - first - second + 2000000003
            actual.durationMsTotal = actual.durationMsTotal - duration + 10000
        end
        local valid = status == 200 and fixture and window.headers(headers, duplicates, "application/json")
            and matches(actual, fixture.answer)
        window:record(phase, valid, latency_ns, #body, nil, fixture and fixture.body_bytes)
        return
    end
    local contentType, cacheControl, encoding
    for name, value in pairs(headers) do
        if name:lower() == "content-type" then
            contentType = value:lower():gsub("%s+", "")
        elseif name:lower() == "cache-control" then
            cacheControl = value:lower()
        elseif name:lower() == "content-encoding" then
            encoding = value
        end
    end
    local actual = parseAnswer(body)
    local key = sharded and (actual and actual.idSum) or nextResponse
    local expected = pending[key]
    pending[key] = nil
    nextResponse = nextResponse + 1
    if sharded and expected then
        if expected.sequence <= lastMatched then
            expected = nil
        else
            lastMatched = expected.sequence
            expected = expected.answer
        end
    end
    if status ~= 200 or cacheControl ~= "no-store" or encoding or not matches(actual, expected)
            or (contentType ~= "application/json" and contentType ~= "application/json;charset=utf-8") then
        incorrect = incorrect + 1
        return
    end
    correct = correct + 1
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
