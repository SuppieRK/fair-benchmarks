def rows($text): $text | split("\n") | map(select(length > 0) | split("\t"));
def names: rows($room_names)[0];
def peers($room): names as [$alpha, $beta, $empty] | {($alpha):["a","b"], ($beta):["c"], ($empty):[]}[$room];
def acknowledged($item): {type:"published", id:$item.id, recipients:(peers($item.body.room) | length)};
def delivery($item): {type:"message", room:$item.body.room, id:$item.id, payload:$item.body.payload};
def latency($values):
    ($values | sort) as $sorted | ($sorted | length) as $n |
    {min:$sorted[0], max:$sorted[-1], mean:($sorted | add / $n),
     p50:$sorted[(($n * 0.50 | ceil) - 1)], p95:$sorted[(($n * 0.95 | ceil) - 1)],
     p99:$sorted[(($n * 0.99 | ceil) - 1)],
     histogram_ms:($sorted | group_by(.) | map({ms:.[0], count:length}))};

names as [$alpha, $beta, $empty] |
(rows($subscriptions) | map({socket:.[0], ack:(.[1] | @base64d | fromjson)})) as $subscribed |
if $subscribed != [
    {socket:"a", ack:{type:"subscribed", room:$alpha}},
    {socket:"b", ack:{type:"subscribed", room:$alpha}},
    {socket:"c", ack:{type:"subscribed", room:$beta}}
] then error("WebSocket subscription acknowledgments did not match the room fixture") else . end |

(rows($corpus) | map({phase:.[0], id:.[1], body:(.[3] | fromjson)})) as $expected |
(rows($sent) | map({id:.[0], started:(.[1] | tonumber), finished:(.[2] | tonumber), ack:(.[3] | @base64d | fromjson)})) as $published |
if ($expected | length) != ($rate * 10) or ($expected | map(.id) | unique | length) != ($expected | length) or
    ($published | map(.id)) != ($expected | map(.id)) or
    ($published | map(.ack)) != ($expected | map(acknowledged(.))) or
    any($published[]; .finished < .started or .finished - .started > 5000) then
    error("WebSocket publish IDs, counts, deadlines, or acknowledgments differ from the plan")
else . end |

(rows($received) | map({socket:.[0], time:(.[1] | tonumber), body:(.[2] | @base64d | fromjson)})) as $observed |
([$expected[] as $item | peers($item.body.room)[] | {socket:., body:delivery($item)}] | sort_by(.socket,.body.id)) as $wanted |
if ($observed | map(del(.time)) | sort_by(.socket,.body.id)) != $wanted then
    error("WebSocket delivery set differs from the expected subscriber, publish ID, or payload")
else . end |

($published | map({key:.id, value:{started:.started, finished:.finished}}) | from_entries) as $times |
($expected | map(select(.phase == "measured"))) as $measured |
($measured | map({key:.id, value:true}) | from_entries) as $active |
($observed | map(. + {latency:(.time - $times[.body.id].started)})) as $deliveries |
# Gatling's independently anchored monotonic clocks can round the same instant to adjacent milliseconds.
if ($measured | length) != ($rate * 8) or any($deliveries[]; .latency < -1 or .latency > 5001) then
    error("WebSocket delivered outside the client observation deadline or the publish count drifted")
else . end |
($deliveries | map(select($active[.body.id]))) as $measured_deliveries |
($published | map(select($active[.id]))) as $measured_publishes |
latency($measured_publishes | map(.finished - .started)) as $acks |
(($measured_publishes | map(.started) | min)) as $first |
((($measured_publishes | map(.finished)) + ($measured_deliveries | map(.time))) | max) as $last |
{
    requests:($measured | length), errors:{failed_requests:0}, duration_s:(($last - $first) / 1000),
    latency_us:($acks | del(.histogram_ms) | with_entries(.value *= 1000)),
    websocket:{
        subscribers:3, outside_observers:1, expected_deliveries:($measured | map(peers(.body.room) | length) | add),
        verified_deliveries:($measured_deliveries | length),
        verified_deliveries_per_second:(($measured_deliveries | length) / (($last - $first) / 1000)),
        publish_ack_latency_ms:$acks, publish_to_receive_latency_ms:latency($measured_deliveries | map([0, .latency] | max)),
        rooms:($measured | group_by(.body.room) | map(.[0].body.room as $room |
            {key:$room,value:{publishes:length, deliveries:(length * (peers($room) | length))}}) | from_entries)
    }
}
