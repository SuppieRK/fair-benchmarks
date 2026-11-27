#!/usr/bin/env bash

prepare_websocket_corpus() {
    local destination=$1 seed=$2 rate=$3 phase count offset
    local hash alpha beta empty
    hash=$(printf 'reliable-benchmarks:rooms:%s' "$seed" | sha256sum)
    alpha="room-${hash:0:20}"
    beta="room-${hash:20:20}"
    empty="room-${hash:40:20}"
    printf '%s\t%s\t%s\n' "$alpha" "$beta" "$empty" > "$destination/rooms.tsv"
    for phase in warmup measured; do
        if [[ $phase == warmup ]]; then
            count=$((rate * 2)); offset=0
        else
            count=$((rate * 8)); offset=$((rate / 4))
        fi
        payload_plan "$seed" "$count" "$count" "$offset" '[128,512,2048,4096]' 2 |
            jq -sr --arg phase "$phase" --arg alpha "$alpha" --arg beta "$beta" --arg empty "$empty" '
                def fill($text; $wanted): [range(0; $wanted; ($text | length)) | $text] | join("") | .[:$wanted];
                map(select(.slot < 1000000)) as $rows |
                range(0; ($rows | length); 8) as $start |
                ($rows[$start:($start + 8)] | sort_by(.random[24]) | to_entries |
                    map(.value + {room:[$alpha,$alpha,$alpha,$alpha,$alpha,$beta,$beta,$empty][.key]}) |
                    sort_by(.random[30]))[] |
                {type:"publish", id:"msg-\(.random[0])-\(.random[1])-\(.random[2])", room:.room,
                 payload:fill("content-\(.random[3])-\(.random[4]) \" "; .size)} as $message |
                [$phase, $message.id, $message.room, ($message | tojson)] | join("\t")
            '
    done > "$destination/corpus.tsv"
}

verify_websocket_window() {
    local directory=$1 rate=$2 verifier=$3
    jq -ne --argjson rate "$rate" \
        --rawfile corpus "$directory/corpus.tsv" --rawfile subscriptions "$directory/subscriptions.tsv" \
        --rawfile room_names "$directory/rooms.tsv" \
        --rawfile sent "$directory/published.tsv" --rawfile received "$directory/received.tsv" \
        -f "$verifier" > "$directory/gatling.json"
}
