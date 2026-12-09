local M = {}
M.__index = M

local function totals()
    return {correct = 0, incorrect = 0, deferred = 0, response_bytes = 0, request_bytes = 0, payload_bytes = 0, latency = {}, failures = {}}
end

function M.open(args, worker)
    assert(args[1] == "closed-window-v2", "benchmark requires closed-window accounting")
    local self = setmetatable({
        path = args[3],
        connections = assert(tonumber(args[4])),
        workers = assert(tonumber(args[5])),
        worker = worker,
        bands = {},
        measured = {[0] = totals()},
        drain = {[0] = totals()},
    }, M)
    self.lanes = math.floor((self.connections - worker) / self.workers) + 1
    for boundary in args[6]:gmatch("%d+") do
        self.bands[#self.bands + 1] = tonumber(boundary)
    end
    window_done = function() self:finish() end
    local fixtures = {}
    for i = 7, #args do
        fixtures[#fixtures + 1] = args[i]
    end
    return self, fixtures
end

function M:shard_slot(connection, sequence)
    assert(connection >= 0 and connection < self.connections and connection % self.workers + 1 == self.worker)
    return sequence * self.lanes + math.floor(connection / self.workers) + 1
end

function M.cyclic_slot(connection, sequence, size)
    return (connection * 8 + sequence) % size + 1
end

-- Match the relevant HTTP header fields, allowing case and permitted OWS.
function M.headers(headers, duplicates, media)
    if duplicates then
        return false
    end
    local mime, cache, length, transfer
    for name, value in pairs(headers) do
        name = name:lower()
        if name == "content-type" then
            mime = value:lower():gsub("[ \t]*;[ \t]*", ";")
        elseif name == "cache-control" then
            cache = value
        elseif name == "content-encoding" then
            return false
        elseif name == "content-length" then
            length = value
        elseif name == "transfer-encoding" then
            transfer = value:lower()
        end
    end
    if transfer and (length or transfer ~= "chunked") then
        return false
    end
    return cache == "no-store" and (mime == media or (media == "application/json" and mime == "application/json;charset=utf-8")),
        length, transfer
end

local function successful(group, ns, payload_bytes)
    -- Bins are indexed by their upper bound in units of 10 microseconds.
    local bucket = math.ceil(ns / 10000)
    group.correct = group.correct + 1
    group.payload_bytes = group.payload_bytes + payload_bytes
    group.latency[bucket] = (group.latency[bucket] or 0) + 1
end

local function record(group, correct, ns, response_bytes, payload_bytes)
    group.response_bytes = group.response_bytes + response_bytes
    if correct then
        successful(group, ns, payload_bytes)
    else
        group.incorrect = group.incorrect + 1
    end
end

function M:file_group(groups, file_bytes)
    local band = 1
    while self.bands[band] and file_bytes >= self.bands[band] do
        band = band + 1
    end
    local group = groups[band]
    if not group then
        group = totals()
        groups[band] = group
    end
    return group
end

function M:record(phase, correct, ns, response_bytes, file_bytes, request_bytes)
    local groups = assert(self[phase])
    record(groups[0], correct, ns, response_bytes, file_bytes or response_bytes)
    if correct and request_bytes then
        groups[0].request_bytes = groups[0].request_bytes + request_bytes
    end
    if file_bytes then
        record(self:file_group(groups, file_bytes), correct, ns, response_bytes, file_bytes)
    end
end

function M:failure(phase, outcome, file_bytes)
    local group = self:file_group(assert(self[phase]), file_bytes)
    group.failures[outcome] = (group.failures[outcome] or 0) + 1
end

function M:capture(connection, sequence, phase, ns, body, file_bytes)
    local group = assert(self[phase])[0]
    if body:find("\0", 1, true) then
        self:record(phase, false, ns, #body, file_bytes)
        return
    end
    if not self.receipts then
        self.receipts = assert(io.open(self.path .. "/worker-" .. self.worker .. ".receipts", "wb"))
    end
    assert(self.receipts:write(connection, "\t", sequence, "\t", phase, "\t", ns, "\t", body, "\0"))
    group.deferred = group.deferred + 1
end

local function pairs_text(values)
    local entries = {}
    for key, count in pairs(values) do
        entries[#entries + 1] = key .. "=" .. count
    end
    return table.concat(entries, ",")
end

function M:finish()
    if self.receipts then
        assert(self.receipts:close())
    end
    local file = assert(io.open(self.path .. "/worker-" .. self.worker .. ".window.tsv", "wb"))
    for _, phase in ipairs({"measured", "drain"}) do
        for band, group in pairs(self[phase]) do
            assert(file:write(phase, "\t", band, "\t", group.correct, "\t", group.incorrect, "\t",
                group.deferred, "\t", group.response_bytes, "\t", group.payload_bytes, "\t",
                pairs_text(group.latency), "\t", pairs_text(group.failures), "\t", group.request_bytes, "\n"))
        end
    end
    assert(file:close())
end

return M
