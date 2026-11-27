local workers = {}

function setup(thread)
    table.insert(workers, thread)
end

function init()
    correct = 0
    incorrect = 0
end

function response(status, headers, body)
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
    local verified, wrong = 0, 0
    for _, thread in ipairs(workers) do
        verified = verified + thread:get("correct")
        wrong = wrong + thread:get("incorrect")
    end
    print(string.format("BENCH_VERIFY %d %d", verified, wrong))
end
