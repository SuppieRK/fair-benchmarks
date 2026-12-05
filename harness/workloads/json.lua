local workers = {}
local keys = {accepted = true, clicks = true, durationMsTotal = true, idSum = true, noteBytes = true}

-- Every permitted key contains only ASCII letters. Decode only escapes that can name one.
local function escapedLetter(hex)
    local code = tonumber(hex, 16)
    if (code >= 65 and code <= 90) or (code >= 97 and code <= 122) then
        return string.char(code)
    end
end

local function parseAnswer(body)
    local remaining = body:match("^%s*{(.*)}%s*$")
    if not remaining then
        return nil
    end
    local fields = {}
    for i = 1, 5 do
        local key, value, rest = remaining:match('^%s*"([A-Za-z0-9\\]+)"%s*:%s*(%d+)%s*(.*)$')
        if key and not keys[key] then
            key = key:gsub('\\u(%x%x%x%x)', escapedLetter)
        end
        if not key or not keys[key] or fields[key] or (#value > 1 and value:sub(1, 1) == "0") then
            return nil
        end
        fields[key] = tonumber(value)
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

function setup(thread)
    table.insert(workers, thread)
    thread:set("workerId", #workers)
end

function init(args)
    corpus = {}
    local path = assert(args[1], "pass the JSON corpus path after the URL")
    sharded = args[2] == "sharded"
    if sharded then
        path = path .. "/" .. workerId .. ".tsv"
    end
    for line in io.lines(path) do
        local body, expected = line:match("^([^\t]+)\t([^\t]+)$")
        table.insert(corpus, {
            request = wrk.format("POST", nil, {["Content-Type"] = "application/json", ["Accept-Encoding"] = "identity"}, body),
            answer = assert(parseAnswer(expected), "malformed expected JSON answer")
        })
    end
    assert(#corpus > 1, "JSON corpus needs varied requests")
    pending, nextRequest, nextResponse = {}, 1, 1
    lastMatched = 0
    correct, incorrect = 0, 0
end

-- Each peak worker owns one HTTP/1.1 connection. Unique receipt IDs tie replies
-- to sent requests, and sequence checks catch duplicates and reordered replies.
function request()
    local fixture = assert(corpus[nextRequest], "JSON corpus exhausted before the window ended")
    local key = sharded and fixture.answer.idSum or nextRequest
    assert(not pending[key], "request correlation key reused")
    pending[key] = sharded and {answer = fixture.answer, sequence = nextRequest} or fixture.answer
    nextRequest = nextRequest + 1
    return fixture.request
end

function response(status, headers, body)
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
    if status ~= 200 or not expected or not actual or cacheControl ~= "no-store" or encoding
            or (contentType ~= "application/json" and contentType ~= "application/json;charset=utf-8") then
        incorrect = incorrect + 1
        return
    end
    for key in pairs(keys) do
        if actual[key] ~= expected[key] then
            incorrect = incorrect + 1
            return
        end
    end
    correct = correct + 1
end

function done()
    local verified, wrong = 0, 0
    for _, thread in ipairs(workers) do
        verified = verified + thread:get("correct")
        wrong = wrong + thread:get("incorrect")
    end
    print(string.format("BENCH_VERIFY %d %d", verified, wrong))
end
