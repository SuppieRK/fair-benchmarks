#!/usr/bin/env bash

uptime_s() {
    local uptime rest
    read -r uptime rest < /proc/uptime
    printf '%s\n' "$uptime"
}

read_proc() {
    local pid=$1 stat
    read -r stat 2>/dev/null < "/proc/$pid/stat" || return 1
    read -ra proc_fields <<< "${stat##*) }"
    [[ ${proc_fields[0]} != Z ]]
}

find_adapter() {
    local start
    read -r adapter_pid start 2>/dev/null < "$BENCH_CONTEXT/process" || return 1
    read_proc "$adapter_pid" && [[ ${proc_fields[19]} == "$start" ]]
}

adapter_descriptor_directory() {
    local adapter_pid descriptor
    if find_adapter; then
        for descriptor in /proc/"$adapter_pid"/fd/*; do
            if [[ -e $descriptor ]]; then
                printf '%s\n' "${descriptor%/*}"
                return 0
            fi
        done
    fi
    printf 'Cannot inspect file descriptors for the foreground adapter in %s\n' "$BENCH_CONTEXT" >&2
    return 1
}

phase() {
    printf '%s\n' "$1" > "$BENCH_CONTEXT/phase"
    printf '%s\t%s\t%s\n' "$(uptime_s)" "$(date -u +%FT%TZ)" "$1" >> "$BENCH_CONTEXT/phases.tsv"
}

base_url() {
    local port
    read -r port < "$BENCH_CONTEXT/port"
    [[ $port =~ ^[1-9][0-9]{0,4}$ ]]
    printf 'http://127.0.0.1:%s\n' "$port"
}

http_options=(--noproxy '*' --http1.1 --silent --show-error --max-time 3)

http() {
    curl "${http_options[@]}" "$@"
}

probe_failure() {
    printf 'Probe failed: %s\n  Sent: %s\n  Expected: %s\n  Observed: %s\n  Evidence: %s\n' "$@" >&2
    return 1
}

probe_preview() {
    local file=$1
    if [[ -f $file ]]; then
        head -c 256 -- "$file" | jq -Rsc .
    else
        printf 'unavailable\n'
    fi
}

http_probe_failure() {
    local probe=$1 request=$2 expected=$3 status=$4 headers=$5 body=$6 evidence=$7 kind=${8:-text}
    local preview
    if [[ $kind == binary && -f $body ]]; then
        preview="$(wc -c < "$body") bytes, SHA-256 $(sha256sum < "$body" | cut -d ' ' -f 1)"
    else
        preview=$(probe_preview "$body")
    fi
    probe_failure "$probe" "$request" "$expected" \
        "HTTP ${status:-unavailable}; headers $(probe_preview "$headers"); body $preview" "$evidence"
}

response_headers_valid() {
    local headers=$1 content_type=$2
    if [[ $(grep -Eic '^cache-control:' "$headers") != 1 ]] ||
        ! grep -Eiq '^cache-control:[[:space:]]*no-store[[:space:]]*$' "$headers"; then
        printf 'Expected exactly one Cache-Control: no-store field. See %s.\n' "$headers" >&2
        return 1
    fi

    [[ $(grep -Eic '^content-type:' "$headers") == 1 ]] &&
        grep -Eiq "^content-type:[[:space:]]*${content_type}[[:space:]]*$" "$headers" &&
        ! grep -Eiq '^content-encoding:' "$headers"
}

health_headers_valid() {
    local headers=$1
    response_headers_valid "$headers" 'text/plain[[:space:]]*;[[:space:]]*charset=utf-8'
}

json_response_valid() {
    local headers=$1 body=$2 expected=$3
    response_headers_valid "$headers" 'application/json([[:space:]]*;[[:space:]]*charset=utf-8)?' &&
        json_body_valid "$body" "$expected"
}

json_body_valid() {
    local body=$1 expected=$2
    # Compare one complete JSON document, then its streamed fields because object binding collapses duplicates.
    jq -se --argjson expected "$expected" 'length == 1 and .[0] == $expected' "$body" > /dev/null || return
    jq --stream -ne --argjson expected "$expected" '
        [inputs | select(length == 2)] | sort ==
        ([$expected | tostream | select(length == 2)] | sort)
    ' "$body" > /dev/null
}

verify_json_window() {
    local directory=$1 verified=$2 workload=$3
    iconv -f UTF-8 -t UTF-8 "$directory/responses.bin" > /dev/null || return
    jq -Rse --slurpfile expected "$directory/expected.ndjson" --argjson count "$verified" --arg workload "$workload" '
        split("\u0000") as $responses |
        if ($responses | length) != ($count + 1) or $responses[-1] != "" or $count > ($expected | length) then
            error("\($workload) response count differs from acknowledged requests")
        else range($count) as $i |
            if ($responses[$i] | fromjson) == $expected[$i] then true
            else error("\($workload) response \($i + 1) does not match its expected body") end
        end
    ' "$directory/responses.bin" > /dev/null || return
    # Preserve repeated fields and check all ordered array positions as well as values.
    tr '\000' '\n' < "$directory/responses.bin" |
        jq --stream -ne --slurpfile expected "$directory/expected.ndjson" --argjson count "$verified" --arg workload "$workload" '
            reduce inputs as $event ({index:0, leaves:[]};
                if ($event | length) == 2 then .leaves += [$event]
                elif ($event[0] | length) == 1 then .index as $i |
                    if (.leaves | sort) == ([$expected[$i] | tostream | select(length == 2)] | sort) then
                        .index += 1 | .leaves = []
                    else error("\($workload) response \($i + 1) has different JSON fields") end
                else . end
            ) | .index == $count and .leaves == []
        ' > /dev/null
}

start_adapter() {
    local readiness_probe=${1:-events}
    local launch_time health_time ready_time deadline status fixture_base cpu_ticks peak_rss expected port
    local health_expected='HTTP 200, Content-Type: text/plain; charset=utf-8, Cache-Control: no-store, no Content-Encoding, body "ok\n"'
    if find_adapter; then
        printf 'Adapter already running in %s\n' "$BENCH_CONTEXT" >&2
        return 1
    fi
    mkdir -p "$BENCH_CONTEXT/uploads" "$BENCH_CONTEXT/spool"
    port=$(python3 -I -c 'import socket
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    print(listener.getsockname()[1])') || return
    printf '%s\n' "$port" > "$BENCH_CONTEXT/port"
    if [[ $readiness_probe == events ]]; then
        fixture_base=$(od -An -N4 -tu4 /dev/urandom)
        fixture_base=$((fixture_base % 100000000 + 1))
        jq -n --argjson base "$fixture_base" \
            '{events:[range(0;8) | {id:($base + .),kind:(if . % 2 == 0 then "view" else "click" end),durationMs:.,note:("event-\(.)")} ]}' \
            > "$BENCH_CONTEXT/ready-request.json"
    fi
    phase startup
    launch_time=$(uptime_s)
    (
        export BENCH_UPLOAD_DIR="$BENCH_CONTEXT/uploads"
        export BENCH_SPOOL_DIR="$BENCH_CONTEXT/spool"
        export PORT="$port"
        export BENCH_SIGNING_KEY_FILE="$BENCH_FIXTURE_DIR/signing-key"
        # Test runners can pass capture pipes on descriptors other than stdin/out/err.
        for descriptor in "/proc/$BASHPID/fd/"*; do
            fd=${descriptor##*/}
            if (( fd > 2 )); then exec {fd}>&-; fi
        done
        launch_adapter
    ) </dev/null >> "$BENCH_CONTEXT/adapter.log" 2>&1 &
    adapter_pid=$!
    if ! read_proc "$adapter_pid"; then
        probe_failure 'adapter startup' 'No request sent' 'A foreground adapter listening for health requests' \
            'The process exited before the readiness probe; see adapter.log' "$BENCH_CONTEXT" || return
    fi
    printf '%s %s\n' "$adapter_pid" "${proc_fields[19]}" > "$BENCH_CONTEXT/process"

    deadline=$((SECONDS + 15))
    until find_adapter &&
        status=$(http -o "$BENCH_CONTEXT/health.body" -D "$BENCH_CONTEXT/health.headers" \
            -w '%{http_code}' "$(base_url)/health" 2>/dev/null) && [[ $status == 200 ]] &&
        cmp -s "$BENCH_CONTEXT/health.body" <(printf 'ok\n'); do
        if ! find_adapter || (( SECONDS >= deadline )); then
            http_probe_failure 'health readiness' "GET http://127.0.0.1:$port/health" "$health_expected" \
                "${status:-unavailable} (adapter exited or readiness timed out; see adapter.log)" \
                "$BENCH_CONTEXT/health.headers" "$BENCH_CONTEXT/health.body" "$BENCH_CONTEXT" || :
            return 1
        fi
        sleep 0.05
    done
    health_time=$(uptime_s)
    health_headers_valid "$BENCH_CONTEXT/health.headers" || {
        http_probe_failure 'health readiness' "GET http://127.0.0.1:$port/health" "$health_expected" \
            "$status" "$BENCH_CONTEXT/health.headers" "$BENCH_CONTEXT/health.body" "$BENCH_CONTEXT" || return
    }
    ready_time=$health_time
    if [[ $readiness_probe == events ]]; then
        status=$(http -H 'Content-Type: application/json' -H 'Accept-Encoding: identity' \
            --data-binary "@$BENCH_CONTEXT/ready-request.json" -D "$BENCH_CONTEXT/ready-response.headers" \
            -o "$BENCH_CONTEXT/ready-response.json" -w '%{http_code}' "$(base_url)/events") ||
            status="${status:-unavailable} (curl failed)"
        ready_time=$(uptime_s)
        expected=$(printf '{"accepted":8,"clicks":4,"durationMsTotal":28,"idSum":%s,"noteBytes":56}' \
            "$((8 * fixture_base + 28))")
        if [[ $status != 200 ]] || ! json_response_valid "$BENCH_CONTEXT/ready-response.headers" \
            "$BENCH_CONTEXT/ready-response.json" "$expected"; then
            http_probe_failure 'JSON readiness' "POST /events with ready-request.json" \
                "HTTP 200 and JSON receipt $expected" "$status" \
                "$BENCH_CONTEXT/ready-response.headers" "$BENCH_CONTEXT/ready-response.json" "$BENCH_CONTEXT" || :
            return 1
        fi
    fi
    read_proc "$adapter_pid"
    cpu_ticks=$((proc_fields[11] + proc_fields[12]))
    peak_rss=$(awk '/^VmHWM:/ { print $2 }' "/proc/$adapter_pid/status")
    jq -nc --argjson pid "$adapter_pid" --argjson start "$launch_time" \
        --arg readiness_probe "$readiness_probe" \
        --argjson health "$health_time" --argjson ready "$ready_time" \
        --argjson ticks "$cpu_ticks" --argjson ticks_per_second "$(getconf CLK_TCK)" \
        --argjson peak "$peak_rss" \
        '{pid:$pid, clock:"proc-uptime", readiness_probe:$readiness_probe, launch_s:$start, health_s:$health, ready_s:$ready,
          health_elapsed_s:((($health-$start)*100|round)/100),
          readiness_elapsed_s:((($ready-$start)*100|round)/100),
          cpu_seconds:($ticks/$ticks_per_second), peak_process_rss_kib:$peak}' \
        >> "$BENCH_CONTEXT/startup.ndjson"
    phase ready
}

stop_adapter() {
    local deadline
    find_adapter || return 0
    phase stopping
    kill -TERM "$adapter_pid" 2>/dev/null || return 0
    deadline=$((SECONDS + 15))
    while find_adapter; do
        if (( SECONDS >= deadline )); then
            printf 'Adapter did not stop after TERM\n' >&2
            kill -KILL "$adapter_pid" 2>/dev/null || :
            return 1
        fi
        sleep 0.05
    done
    wait "$adapter_pid" 2>/dev/null || :
    phase stopped
}

telemetry_sample() {
    local uptime rest target='' generator='' stage='' rss peak
    read -r uptime rest < /proc/uptime
    read -r stage 2>/dev/null < "$BENCH_CONTEXT/phase" || :
    if find_adapter; then
        target="$adapter_pid,$((proc_fields[11] + proc_fields[12]))"
        read -r rss peak < <(awk '/^VmRSS:/ { rss=$2 } /^VmHWM:/ { peak=$2 } END { print rss, peak }' \
            "/proc/$adapter_pid/status" 2>/dev/null) || :
        target="$target,${rss:-},${peak:-}"
    else
        target=',,,'
    fi
    if [[ -s "$BENCH_CONTEXT/generator" ]]; then
        local pid
        read -r pid < "$BENCH_CONTEXT/generator"
        if read_proc "$pid"; then
            generator="$pid,$((proc_fields[11] + proc_fields[12]))"
            read -r rss peak < <(awk '/^VmRSS:/ { rss=$2 } /^VmHWM:/ { peak=$2 } END { print rss, peak }' \
                "/proc/$pid/status" 2>/dev/null) || :
            generator="$generator,${rss:-},${peak:-}"
        fi
    fi
    printf '%s,%s,%s,%s,%s,%s\n' "$uptime" "$stage" "$target" "${generator:-,,,}" \
        "$(awk '/^MemAvailable:/ { print $2 }' /proc/meminfo)" \
        "$(awk '/^cpu / {print $2 "," $3 "," $4 "," $5 "," $6 "," $7 "," $8 "," $9}' /proc/stat)"
}
