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

prepare_json_corpus() {
    local destination=$1 seed=$2 count=$3 start=${4:-0}
    jq -nr --argjson seed "$seed" --argjson count "$count" --argjson start "$start" '
        def mix: (. * 48271) % 2147483647;
        def note($token; $requested):
            ([range(0; $requested; ($token | length)) | $token] | join("") | .[:$requested]);
        [
          range($start; $start + $count) as $batch |
          (($seed + 1 + $batch * 104729) | mix | mix) as $token |
          {
            order: $token,
            events: [
              range(8) as $i |
              ($batch % 4) as $band |
              ([12, 96, 512, 2048][$band] - $i) as $length |
              {
                id: (1000000000 + ($token % 1000000000) + $i),
                kind: (if ($token + $i) % 3 == 0 then "click" else "view" end),
                durationMs: (($token + $i * 313) % 60001),
                note: note("\($token)-\($i) \"\\"; $length)
              }
            ]
          }
          | if (.events | map(.note | length)) == [range(8) | [12, 96, 512, 2048][$batch % 4] - .]
            then . else error("Invalid generated note sizes") end
        ] | sort_by(.order)[] | .events as $events |
        [
          ({events:$events} | tojson),
          {
            accepted: ($events | length),
            clicks: ($events | map(select(.kind == "click")) | length),
            durationMsTotal: ($events | map(.durationMs) | add),
            idSum: ($events | map(.id) | add),
            noteBytes: ($events | map(.note | utf8bytelength) | add)
          } | if type == "object" then tojson else . end
        ] | join("\t")
    ' > "$destination"
}
