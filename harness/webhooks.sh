#!/usr/bin/env bash

prepare_webhook_key() {
    local destination=$1 seed=$2
    printf 'reliable-benchmarks:webhook:%s' "$seed" | openssl dgst -sha256 -binary > "$destination"
}

prepare_webhook_corpus() {
    local directory=$1 seed=$2 count=$3 offset=$4 key_file=$5
    local id status position step body signature digit key_hex
    local hex=0123456789abcdef
    mkdir -p "$directory/requests"
    key_hex=$(od -An -v -tx1 "$key_file" | tr -d '[:space:]')
    payload_plan "$seed" "$count" "$count" "$offset" '[512,1024,2048,3584]' 2 |
        jq -sr '
            def fill($text; $wanted): [range(0; $wanted; ($text | length)) | $text] | join("") | .[:$wanted];
            map(select(.slot < 1000000)) as $rows | ($rows | length / 5) as $invalid_count |
            ($rows | sort_by(.random[29]) | .[:$invalid_count] |
                map({key:(.slot | tostring), value:true}) | from_entries) as $invalid |
            range($rows | length) as $i | $rows[$i] as $row | $row.random as $random |
            (if $invalid[$row.slot | tostring] then 403 else 200 end) as $status |
            {eventId:"wh-\($random[0])-\($random[1])-\($random[2])", documentId:"doc-\($random[3])",
             kind:(if $random[4] % 2 == 0 then "document.uploaded" else "document.deleted" end), detail:""} as $event |
            ($row.size - ($event | tojson | length) - 3 - $random[5] % 32) as $detail |
            ($event | .detail = fill("note-\($random[6])-\($random[7]) "; $detail) |
                if $random[8] % 2 == 0 then .detail = ("\"" + .detail[1:]) else . end |
                if $random[9] % 2 == 0 then (to_entries | reverse | from_entries) else . end | tojson) as $body |
            [$event.eventId, ($status | tostring), ($random[10] % 64 | tostring), ($random[11] % 15 + 1 | tostring),
                ($body + (" " * ($row.size - ($body | length))))] | join("\t")
        ' > "$directory/plan.tmp"
    while IFS=$'\t' read -r id status position step body; do
        printf '%s' "$body" > "$directory/requests/$id.json"
        signature=$(openssl dgst -sha256 -mac HMAC -macopt "hexkey:$key_hex" "$directory/requests/$id.json")
        signature=${signature##* }
        if [[ $status == 403 ]]; then
            digit=$(( (16#${signature:position:1} + step) % 16 ))
            signature=${signature:0:position}${hex:digit:1}${signature:$((position + 1))}
            printf '%s\t403\tsha256=%s\t{"error":"invalid_signature"}\n' "$id" "$signature"
        else
            printf '%s\t200\tsha256=%s\t{"accepted":true,"eventId":"%s"}\n' "$id" "$signature" "$id"
        fi
    done < "$directory/plan.tmp" > "$directory/corpus.tsv"
    rm -- "$directory/plan.tmp"
}

prepare_webhook_runner() {
    local project=$1 build=$2 log=$3
    webhook_java="${PILOT_JAVA_HOME:?Set PILOT_JAVA_HOME to Linux Temurin 27.0.1.1+4}/bin/java"
    "$webhook_java" -version 2> "$build/java-version.txt" || return
    grep -Fq '27.0.1.1+4' "$build/java-version.txt" || return
    JAVA_HOME="${webhook_java%/bin/java}" mvn -B -ntp -f "$project/pom.xml" \
        "-Dbench.build.directory=$build/gatling" "-Dmdep.outputFile=$build/gatling-classpath" \
        compile dependency:build-classpath > "$log" 2>&1 || return
    webhook_classpath="$build/gatling/classes:$(<"$build/gatling-classpath")"
    tr ':' '\n' < "$build/gatling-classpath" | while IFS= read -r artifact || [[ -n $artifact ]]; do
        sha256sum -- "$artifact"
    done > "${log%/*}/gatling-runtime-artifacts.txt"
}

verify_webhook_window() {
    local directory=$1 count=$2 id status response started completed latency
    local tab=$'\t'
    LC_ALL=C sort -t "$tab" -k1,1 "$directory/corpus.tsv" > "$directory/expected.sorted"
    LC_ALL=C sort -t "$tab" -k1,1 "$directory/received.tsv" > "$directory/received.sorted"
    cmp <(cut -f1,2 "$directory/expected.sorted") <(cut -f1,2 "$directory/received.sorted") || return
    cut -f4 "$directory/expected.sorted" > "$directory/expected.ndjson"
    while IFS=$'\t' read -r id status response started completed latency; do
        printf '%s' "$response" | base64 -d || return
        printf '\0'
    done < "$directory/received.sorted" > "$directory/responses.bin"
    verify_json_window "$directory" "$count" webhook || return
    rm -- "$directory/expected.sorted" "$directory/received.sorted"
}

summarize_webhook_window() {
    local directory=$1 count=$2
    jq -Rnc --argjson count "$count" '
        def latency($values):
            ($values | sort) as $sorted | ($sorted | length) as $n |
            {min:$sorted[0], max:$sorted[-1], mean:($sorted | add / $n),
             p50:$sorted[(($n * 0.50 | ceil) - 1)], p90:$sorted[(($n * 0.90 | ceil) - 1)],
             p95:$sorted[(($n * 0.95 | ceil) - 1)], p99:$sorted[(($n * 0.99 | ceil) - 1)]};
        def class_stats($rows):
            {correct:($rows | length), latency_ms:latency($rows | map(.latency)),
             histogram_ms:($rows | map(.latency) | group_by(.) | map({ms:.[0], count:length}))};
        [inputs | split("\t") | {status:(.[1]|tonumber), started:(.[3]|tonumber),
                completed:(.[4]|tonumber), latency:(.[5]|tonumber)}] as $rows |
        ($rows | map(select(.status == 200))) as $valid |
        ($rows | map(select(.status == 403))) as $invalid |
        if ($valid | length) != ($count * 4 / 5) or ($invalid | length) != ($count / 5) or
            ($rows | length) != $count or any($rows[]; .latency < 0 or .completed < .started) then
            error("webhook run differed from its fixed request count or validity mix")
        else {requests:$count, errors:{failed_requests:0},
              duration_s:((($rows | map(.completed) | max) - ($rows | map(.started) | min)) / 1000),
              latency_us:(latency($rows | map(.latency)) | with_entries(.value *= 1000)),
              classes:{valid:class_stats($valid), invalid:class_stats($invalid)}} end
    ' < "$directory/received.tsv"
}
