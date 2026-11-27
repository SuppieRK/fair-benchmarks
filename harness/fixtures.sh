#!/usr/bin/env bash

prepare_fixtures() {
    local destination=$1
    mkdir -p "$destination/files"
    printf '%s' 'bench-v1-test-key' > "$destination/signing-key"
    printf 'abc' > "$destination/files/doc-001.bin"
    printf '\000\012\377\102' > "$destination/files/doc-002.bin"
    local size
    for size in 64 4096 65536; do
        head -c "$size" /dev/urandom > "$destination/files/size-$size.bin"
    done
    cat > "$destination/catalog.json" <<'JSON'
[
  {"id":105,"category":"books","name":"Guide","priceCents":1200},
  {"id":102,"category":"tools","name":"Driver","priceCents":750},
  {"id":101,"category":"books","name":"Guide","priceCents":1000},
  {"id":104,"category":"tools","name":"Tape","priceCents":400},
  {"id":103,"category":"books","name":"Atlas","priceCents":1800}
]
JSON
}

# Keep every eight-body block centered: one positive and negative offset per size band.
# Hash-independent entropy assigns direction, jitter and wire order without exposing the seed.
payload_plan() {
    local seed=$1 count=$2 planned=$3 offset=$4 centers=$5 stride=$6
    head -c "$(( (count + 1) * 128 ))" /dev/zero |
        openssl enc -aes-128-ctr -K "$seed" -iv "$(printf '%016x%016x' "$((offset + 65536))" 0)" |
        od -An -v -w128 -tu4 |
        jq -Rnc --argjson count "$count" --argjson planned "$planned" --argjson offset "$offset" \
            --argjson centers "$centers" --argjson stride "$stride" '
            [inputs | [scan("[0-9]+") | tonumber]] as $random |
            if ($random | length) != ($count + 1) or ($count % 8 != 0) or ($planned % 8 != 0) or $planned > $count
            then error("invalid payload plan") else . end |
            range(0; $count + 1; 8) as $start |
            (if $start == $planned then
                {size:(($centers | add / length) + (if $offset == 0 then 1 else 0 end)),
                 slot:(1000000 + $offset), envelope:0, random:$random[$count]}
             else empty end),
            ([
                range($start; ([($start + 8), $count] | min)) as $i |
                (($i % 8) / 2 | floor) as $band |
                ($offset + ($i / 8 | floor)) as $block |
                $random[$i - ($i % 2)] as $pair |
                (if ($i % 2 == 0) == ($pair[1] % 2 == 0) then 1 else -1 end) as $sign |
                ($stride * $block + (if $stride == 2 then 1 + $pair[0] % 2 else 16 + $pair[0] % 32 end)) as $distance |
                {size:($centers[$band] + $sign * $distance), slot:($offset * 8 + $i),
                 envelope:($sign * ($pair[2] % 16)), random:$random[$i]}
            ] | sort_by(.random[30])[])
        '
}

prepare_json_corpus() {
    local destination=$1 seed=$2 count=$3 planned=$4 offset=$5
    payload_plan "$seed" "$count" "$planned" "$offset" '[1100,2350,6000,12510]' 2 |
        jq -r '
            def repeat($text; $requested):
                ([range(0; $requested; ($text | length)) | $text] | join("") | .[:$requested]);

            .size as $size | .random as $random |
            [range(8) as $i | {
                id: (($random[3 * $i] % 268435455) * 8 + $i + 1),
                kind: (if $random[3 * $i + 1] % 2 == 0 then "click" else "view" end),
                durationMs: ($random[3 * $i + 2] % 60001),
                note: ""
            }] as $headers |
            ($size - ({events:$headers} | tojson | utf8bytelength) - 8 - $random[25] % 96) as $room |
            ($room / 8 | floor) as $base |
            [$headers | to_entries[] | .key as $i |
                ($random[26 + ($i / 2 | floor)] % (($base / 4 | floor) + 1)) as $jitter |
                ($base + (if $i < $room % 8 then 1 else 0 end) +
                    (if $i % 2 == 0 then $jitter else -$jitter end)) as $length |
                .value | .note = repeat("note-\($random[3 * $i])-\($random[3 * $i + 2]) "; $length) |
                if $random[3 * $i + 1] % 4 < 2 then .note = ("\"" + .note[1:]) else . end
            ] as $events |
            if any($events[]; (.note | length) > 2048) then error("invalid generated note size") else . end |
            ({events:$events} | tojson) as $body |
            ($size - ($body | utf8bytelength)) as $padding |
            if $padding < 0 then error("generated JSON exceeds its wire size") else . end |
            [
                ($body + (" " * $padding)),
                ({
                    accepted: ($events | length),
                    clicks: ($events | map(select(.kind == "click")) | length),
                    durationMsTotal: ($events | map(.durationMs) | add),
                    idSum: ($events | map(.id) | add),
                    noteBytes: ($events | map(.note | utf8bytelength) | add)
                } | tojson)
            ] | join("\t")
        ' > "$destination"
}

record_payload_sizes() {
    local planned=$1 completed=$2 wire_mean=$3 file_mean=$4 sizes=$5
    LC_ALL=C awk -F '\t' -v planned="$planned" -v completed="$completed" \
        -v wire_mean="$wire_mean" -v file_mean="$file_mean" '
        NR <= completed {
            invalid += ($1 <= 0 || wire[$1]++)
            if (file_mean) invalid += ($2 <= 0 || file[$2]++)
            wire_total += $1
            file_total += $2
            if (NR == 1 || $1 < min) min = $1
            if ($1 > max) max = $1
        }
        END {
            if ((completed != planned && completed != planned + 1) || NR < completed || invalid ||
                wire_total != completed * wire_mean || file_total != completed * file_mean) {
                print "Payload sizes did not match the timed load profile (" completed " completed)" > "/dev/stderr"
                exit 1
            }
            printf "{\"requests\":%d,\"distinct_sizes\":%d,\"wire_bytes\":{\"min\":%d,\"max\":%d,\"mean\":%d,\"total\":%d}",
                completed, completed, min, max, wire_mean, wire_total
            if (file_mean) printf ",\"file_bytes\":{\"mean\":%d,\"total\":%d}", file_mean, file_total
            print "}"
        }
    ' "$sizes"
}
