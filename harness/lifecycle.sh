#!/usr/bin/env bash

uptime_s() {
    local uptime rest
    read -r uptime rest < /proc/uptime
    printf '%s\n' "$uptime"
}

read_proc() {
    local stat
    read -r stat 2>/dev/null < "/proc/$1/stat" || return 1
    read -ra proc_fields <<< "${stat##*) }"
    [[ ${proc_fields[0]} != Z ]]
}

find_adapter() {
    local start
    read -r adapter_pid start 2>/dev/null < "$BENCH_CONTEXT/process" || return 1
    read_proc "$adapter_pid" && [[ ${proc_fields[19]} == "$start" ]]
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

response_headers_valid() {
    local headers=$1 content_type=$2
    if [[ $(grep -Eic '^cache-control:' "$headers") != 1 ]] ||
        ! grep -Eiq '^cache-control:[[:space:]]*no-store[[:space:]]*$' "$headers"; then
        printf 'Expected exactly one Cache-Control: no-store field. See %s.\n' "$headers" >&2
        return 1
    fi

    [[ $(grep -Eic '^content-type:' "$headers") == 1 ]] &&
        grep -Eiq "^content-type:[[:space:]]*$content_type[[:space:]]*$" "$headers" &&
        ! grep -Eiq '^content-encoding:' "$headers"
}

health_headers_valid() {
    response_headers_valid "$1" 'text/plain[[:space:]]*;[[:space:]]*charset=utf-8'
}

json_response_valid() {
    local headers=$1 body=$2 expected=$3
    response_headers_valid "$headers" 'application/json([[:space:]]*;[[:space:]]*charset=utf-8)?' &&
        # Streaming jq preserves repeated fields when comparing these flat response objects.
        jq --stream -ne --argjson expected "$expected" '
            [inputs | select(length == 2)] | sort ==
            ($expected | to_entries | map([[.key], .value]) | sort)
        ' "$body" > /dev/null
}

start_adapter() {
    local readiness_probe=${1:-events}
    local launch_time health_time ready_time deadline status fixture_base cpu_ticks peak_rss expected
    if find_adapter; then
        printf 'Adapter already running in %s\n' "$BENCH_CONTEXT" >&2
        return 1
    fi
    mkdir -p "$BENCH_CONTEXT/uploads" "$BENCH_CONTEXT/spool"
    : > "$BENCH_CONTEXT/port"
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
        export BENCH_PORT_FILE="$BENCH_CONTEXT/port"
        export BENCH_SIGNING_KEY_FILE="$BENCH_FIXTURE_DIR/signing-key"
        # Test runners can pass capture pipes on descriptors other than stdin/out/err.
        for descriptor in /proc/$BASHPID/fd/*; do
            fd=${descriptor##*/}
            if (( fd > 2 )); then exec {fd}>&-; fi
        done
        launch_adapter
    ) </dev/null >> "$BENCH_CONTEXT/adapter.log" 2>&1 &
    adapter_pid=$!
    read_proc "$adapter_pid"
    printf '%s %s\n' "$adapter_pid" "${proc_fields[19]}" > "$BENCH_CONTEXT/process"

    deadline=$((SECONDS + 15))
    until [[ -s "$BENCH_CONTEXT/port" ]] &&
        status=$(http -o "$BENCH_CONTEXT/health.body" -D "$BENCH_CONTEXT/health.headers" \
            -w '%{http_code}' "$(base_url)/health" 2>/dev/null) && [[ $status == 200 ]] &&
        cmp -s "$BENCH_CONTEXT/health.body" <(printf 'ok\n'); do
        if ! find_adapter || (( SECONDS >= deadline )); then
            printf 'Health readiness failed. See %s/adapter.log\n' "$BENCH_CONTEXT" >&2
            return 1
        fi
        sleep 0.05
    done
    health_time=$(uptime_s)
    health_headers_valid "$BENCH_CONTEXT/health.headers"
    ready_time=$health_time
    if [[ $readiness_probe == events ]]; then
        status=$(http -H 'Content-Type: application/json' -H 'Accept-Encoding: identity' \
            --data-binary "@$BENCH_CONTEXT/ready-request.json" -D "$BENCH_CONTEXT/ready-response.headers" \
            -o "$BENCH_CONTEXT/ready-response.json" -w '%{http_code}' "$(base_url)/events")
        ready_time=$(uptime_s)
        expected=$(printf '{"accepted":8,"clicks":4,"durationMsTotal":28,"idSum":%s,"noteBytes":56}' \
            "$((8 * fixture_base + 28))")
        if [[ $status != 200 ]] || ! json_response_valid "$BENCH_CONTEXT/ready-response.headers" \
            "$BENCH_CONTEXT/ready-response.json" "$expected"; then
            printf 'JSON readiness failed. See %s/ready-response.headers and .json\n' "$BENCH_CONTEXT" >&2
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

upload_fixture() {
    printf '\000\012\377\102' > "$BENCH_CONTEXT/fixture.bin"
    {
        printf '%s\r\n' '--bench-b' 'Content-Disposition: form-data; name="file"; filename="binary.bin"' \
            'Content-Type: application/octet-stream' ''
        cat "$BENCH_CONTEXT/fixture.bin"
        printf '\r\n'
        printf '%s\r\n' '--bench-b' 'Content-Disposition: form-data; name="documentId"' \
            '' 'doc-002' '--bench-b--'
    } > "$BENCH_CONTEXT/multipart.bin"
    http -H 'Content-Type: multipart/form-data; boundary=bench-b' -H 'Expect:' \
        --data-binary "@$BENCH_CONTEXT/multipart.bin" -D "$BENCH_CONTEXT/upload.headers" \
        -o "$BENCH_CONTEXT/upload.json" -w '%{http_code}\n' "$(base_url)/uploads" > "$BENCH_CONTEXT/upload.status"
}

verify_upload() {
    [[ $(<"$BENCH_CONTEXT/upload.status") == 201 ]]
    grep -Eiq '^content-type:[[:space:]]*application/json([[:space:]]*;[[:space:]]*charset=utf-8)?[[:space:]]*$' \
        "$BENCH_CONTEXT/upload.headers"
    grep -Eiq '^cache-control:[[:space:]]*no-store[[:space:]]*$' "$BENCH_CONTEXT/upload.headers"
    ! grep -Eiq '^content-encoding:' "$BENCH_CONTEXT/upload.headers" || return 1
    jq -e '. == {id:"doc-002",bytes:4,sha256:"0eaaf242768a368b08ed0cf461afb2a7c3d01d61e16421950b11eb89893b63fe"}' \
        "$BENCH_CONTEXT/upload.json" >/dev/null
    verify_stored_bytes
}

verify_stored_bytes() {
    cmp "$BENCH_CONTEXT/fixture.bin" "$BENCH_CONTEXT/uploads/doc-002.bin"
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
