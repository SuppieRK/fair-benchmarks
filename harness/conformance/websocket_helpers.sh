# The scenario callbacks and teardown read the local state inside the ws_case subshell.
# shellcheck disable=SC2030,SC2031

# Each case owns independent client processes and per-socket transcripts.
ws_case() (
    local name=$1 base
    shift
    local ws_dir="$BENCH_CONTEXT/websocket-cases/$name" ws_url ws_control
    local ws_client=${PILOT_WEBSOCAT:-websocat} ws_deadline=0 ws_actual
    local -A ws_pids=() ws_inputs=() ws_seen=()
    mkdir -p -- "$ws_dir" || return
    base=$(base_url) || return
    ws_url="ws://${base#http://}/ws"
    ws_control=$(mktemp -d /tmp/fair-benchmarks-ws.XXXXXXXX) || return
    trap ws_reap EXIT
    "$@"
)

# Each named check runs on the same live sockets as the steps before and after it.
# Save its exit status so ShellSpec can report the steps individually after the final drain.
record_ws_session() {
    local dir="$BENCH_CONTEXT/websocket-cases/$1" status=0
    mkdir -p -- "$dir" && : > "$dir/checks.tsv" || return
    ws_case "$@" > "$dir/session.log" 2>&1 || status=$?
    printf 'complete\t%d\n' "$status" >> "$dir/checks.tsv"
}

ws_step() {
    local label=$1 status=0
    shift
    "$@" || status=$?
    printf '%s\t%d\n' "$label" "$status" >> "$ws_dir/checks.tsv" || return
    return "$status"
}

expect_ws_step() {
    local dir="$BENCH_CONTEXT/websocket-cases/$1" status
    status=$(awk -F '\t' -v label="$2" '$1 == label { print $2 }' "$dir/checks.tsv") || return
    if [[ $status == 0 ]]; then return 0; fi
    if [[ -z $status ]]; then
        printf 'WebSocket session stopped before this check: %s\n' "$2" >&2
    else
        printf 'WebSocket check failed: %s (exit %s)\n' "$2" "$status" >&2
    fi
    cat -- "$dir/session.log" >&2
    return 1
}

ws_reap() {
    local fd pid
    for fd in "${ws_inputs[@]}"; do
        exec {fd}>&-
    done
    for pid in "${ws_pids[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            kill -CONT "$pid" 2>/dev/null || :
            kill -TERM "$pid" 2>/dev/null || :
        fi
        wait "$pid" 2>/dev/null || :
    done
    rmdir -- "$ws_control" 2>/dev/null || :
}

ws_ms() {
    local uptime
    read -r uptime _ < /proc/uptime
    printf '%s\n' "$((10#${uptime/./} * 10))"
}

ws_connect() {
    local peer=$1 mode=${2:--t} fd inherited
    local deadline=$(( $(ws_ms) + 5000 ))
    mkfifo -- "$ws_control/$peer.input" || return
    : > "$ws_dir/$peer.expected"
    (
        for inherited in "${ws_inputs[@]}"; do
            exec {inherited}>&-
        done
        exec "$ws_client" -vv -E --linemode-strip-newlines --close-status-code 1000 "$mode" "$ws_url" \
            < "$ws_control/$peer.input" > "$ws_dir/$peer.received" 2> "$ws_dir/$peer.log"
    ) &
    ws_pids[$peer]=$!
    exec {fd}>"$ws_control/$peer.input" || return
    ws_inputs[$peer]=$fd
    rm -f -- "$ws_control/$peer.input" || return
    until grep -q 'Connected to ws, response headers:' "$ws_dir/$peer.log" 2>/dev/null; do
        if ! kill -0 "${ws_pids[$peer]}" 2>/dev/null || (( $(ws_ms) >= deadline )); then
            printf 'WebSocket upgrade failed for %s. See %s/%s.log\n' "$peer" "$ws_dir" "$peer" >&2
            return 1
        fi
        sleep 0.02
    done
    if grep -Eiq '(^|[ ,{])sec-websocket-(extensions|protocol):' "$ws_dir/$peer.log"; then
        printf 'Unexpected WebSocket extension or subprotocol for %s\n' "$peer" >&2
        return 1
    fi
}

ws_send() {
    local peer=$1 value=$2
    ws_deadline=$(( $(ws_ms) + 5000 ))
    printf '%s\n' "$value" >> "$ws_dir/$peer.sent" &&
        printf '%s\n' "$value" >&"${ws_inputs[$peer]}"
}

ws_next() {
    local peer=$1 index=$(( ${ws_seen[$1]:-0} + 1 ))
    while (( $(wc -l < "$ws_dir/$peer.received") < index )); do
        if ! kill -0 "${ws_pids[$peer]}" 2>/dev/null || (( $(ws_ms) >= ws_deadline )); then
            printf 'Missing frame %s on %s. See %s/%s.received\n' "$index" "$peer" "$ws_dir" "$peer" >&2
            return 1
        fi
        sleep 0.02
    done
    ws_actual="$ws_dir/$peer.latest.json"
    sed -n "${index}p" "$ws_dir/$peer.received" > "$ws_actual"
}

ws_compare() {
    local peer=$1 expected=$2
    if ! jq -se --argjson expected "$expected" 'length == 1 and .[0] == $expected' "$ws_actual" > /dev/null ||
        ! json_body_valid "$ws_actual" "$expected"; then
        printf 'Unexpected frame %s on %s. Expected %s. See %s/%s.received\n' \
            "$(( ${ws_seen[$peer]:-0} + 1 ))" "$peer" "$expected" "$ws_dir" "$peer" >&2
        return 1
    fi
    printf '%s\n' "$expected" >> "$ws_dir/$peer.expected" || return
    ws_seen[$peer]=$(( ${ws_seen[$peer]:-0} + 1 ))
}

ws_expect() {
    ws_next "$1" && ws_compare "$1" "$2"
}

ws_quiet() {
    local peer
    sleep 1
    for peer in "${!ws_pids[@]}"; do
        if (( $(wc -l < "$ws_dir/$peer.received") != ${ws_seen[$peer]:-0} )) ||
            { [[ -v 'ws_inputs[$peer]' ]] && ! kill -0 "${ws_pids[$peer]}" 2>/dev/null; }; then
            printf 'Unexpected frame count or close on %s. See %s/%s.received and .expected\n' \
                "$peer" "$ws_dir" "$peer" >&2
            return 1
        fi
    done
}

ws_end_input() {
    local peer=$1 fd=${ws_inputs[$1]}
    exec {fd}>&-
    unset 'ws_inputs[$peer]'
}

ws_disconnect() {
    local peer=$1 deadline=$(( $(ws_ms) + 5000 ))
    ws_end_input "$peer" || return
    while kill -0 "${ws_pids[$peer]}" 2>/dev/null; do
        (( $(ws_ms) < deadline )) || return 1
        sleep 0.02
    done
    wait "${ws_pids[$peer]}"
}

ws_close_code() {
    local peer=$1 code=$2
    local pattern="The close message is .*status_code: $code([, }]|$)"
    until grep -Eq "$pattern" "$ws_dir/$peer.log"; do
        if ! kill -0 "${ws_pids[$peer]}" 2>/dev/null || (( $(ws_ms) >= ws_deadline )); then
            # The client can write the close frame and exit after the previous read.
            if grep -Eq "$pattern" "$ws_dir/$peer.log"; then break; fi
            printf 'Expected close code %s on %s. See %s/%s.log\n' "$code" "$peer" "$ws_dir" "$peer" >&2
            return 1
        fi
        sleep 0.02
    done
    ws_end_input "$peer"
}

ws_subscribe() {
    local peer=$1 room=$2
    ws_send "$peer" "{\"type\":\"subscribe\",\"room\":\"$room\"}" &&
        ws_expect "$peer" "{\"type\":\"subscribed\",\"room\":\"$room\"}"
}

ws_request_body() {
    jq -cn --arg room "$1" --arg id "$2" --arg payload "$3" '{type:"publish",$room,$id,$payload}'
}

ws_delivery_body() {
    jq -cn --arg room "$1" --arg id "$2" --arg payload "$3" '{type:"message",$room,$id,$payload}'
}

ws_publish() {
    local sender=$1 room=$2 id=$3 payload=$4 body delivery peer
    shift 4
    body=$(ws_request_body "$room" "$id" "$payload") || return
    delivery=$(ws_delivery_body "$room" "$id" "$payload") || return
    ws_send "$sender" "$body" &&
        ws_expect "$sender" "{\"type\":\"published\",\"id\":\"$id\",\"recipients\":$#}" || return
    for peer in "$@"; do
        ws_expect "$peer" "$delivery" || return
    done
}
