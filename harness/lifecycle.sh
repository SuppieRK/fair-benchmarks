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

health_headers_valid() {
    if [[ $(grep -Eic '^cache-control:' "$1") != 1 ]] ||
        ! grep -Eiq '^cache-control:[[:space:]]*no-store[[:space:]]*$' "$1"; then
        printf 'Expected exactly one Cache-Control: no-store field. See %s.\n' "$1" >&2
        return 1
    fi

    [[ $(grep -Eic '^content-type:' "$1") == 1 ]] &&
        grep -Eiq '^content-type:[[:space:]]*text/plain[[:space:]]*;[[:space:]]*charset=utf-8[[:space:]]*$' "$1" &&
        ! grep -Eiq '^content-encoding:' "$1"
}

verify_missing_health_path() {
    local url=$1 path=$2 evidence="$BENCH_CONTEXT/$3" status
    printf '%s\n' "$path" > "$evidence.path"
    status=$(http -H 'Accept-Encoding: identity' -w '%{http_code}' \
        -D "$evidence.headers" -o "$evidence.body" "$url$path") || return
    printf '%s\n' "$status" > "$evidence.status"
    if [[ $status != 404 ]]; then
        printf 'GET %s with identity encoding expected HTTP 404, got %s.\n' "$path" "$status" >&2
        return 1
    fi
}

verify_health() {
    local url attempt random_bytes nonce nested_nonce query_path query_status query_connections method method_status evidence
    local -a responses
    local -a requests=(-H 'Accept-Encoding: identity' -w '%{http_code} %{num_connects}\n')
    url=$(base_url)
    random_bytes=$(od -An -N40 -tx1 /dev/urandom | tr -d '[:space:]')
    query_path="/health?${random_bytes:0:16}=${random_bytes:16:16}"
    nonce=${random_bytes:32:16}
    nested_nonce=${random_bytes:48}
    printf '%s\n' "$query_path" > "$BENCH_CONTEXT/health-query.path"
    # Suppress curl's default Accept field because zrk leaves it unset.
    http "${requests[@]}" -H 'Accept:' \
        -D "$BENCH_CONTEXT/health-first.headers" -o "$BENCH_CONTEXT/health-first.body" "$url/health" \
        --next "${http_options[@]}" "${requests[@]}" -H 'Accept: */*' \
        -D "$BENCH_CONTEXT/health-second.headers" -o "$BENCH_CONTEXT/health-second.body" "$url/health" \
        --next "${http_options[@]}" "${requests[@]}" -H 'Accept: text/plain' \
        -D "$BENCH_CONTEXT/health-query.headers" -o "$BENCH_CONTEXT/health-query.body" "$url$query_path" \
        > "$BENCH_CONTEXT/health-repeated.status"
    mapfile -t responses < "$BENCH_CONTEXT/health-repeated.status"
    if [[ ${responses[0]:-} != '200 1' || ${responses[1]:-} != '200 0' ]]; then
        printf 'Expected GET /health without Accept and with Accept: */* to return HTTP 200 on one connection (got %s and %s). See health-repeated.status.\n' \
            "${responses[0]:-missing}" "${responses[1]:-missing}" >&2
        return 1
    fi

    read -r query_status query_connections <<< "${responses[2]:-}"
    printf '%s\n' "$query_status" > "$BENCH_CONTEXT/health-query.status"
    if [[ $query_status != 200 ]]; then
        printf 'GET %s with identity encoding and Accept: text/plain expected HTTP 200, got %s.\n' \
            "$query_path" "$query_status" >&2
        return 1
    fi
    if [[ $query_connections != 0 ]]; then
        printf 'The GET %s request opened a new connection after two successful GETs.\n' "$query_path" >&2
        return 1
    fi

    for attempt in first second query; do
        if ! cmp -s "$BENCH_CONTEXT/health-$attempt.body" <(printf 'ok\n') ||
            ! health_headers_valid "$BENCH_CONTEXT/health-$attempt.headers"; then
            printf 'Unexpected GET /health response for the %s probe. See health-%s.body and .headers.\n' \
                "$attempt" "$attempt" >&2
            return 1
        fi
    done

    verify_missing_health_path "$url" "/health-$nonce" health-miss || return
    verify_missing_health_path "$url" "/health/$nonce" health-descendant || return
    verify_missing_health_path "$url" "/health/${nested_nonce:0:16}/${nested_nonce:16}" health-nested-descendant || return
    verify_missing_health_path "$url" '/HEaltH' health-mixed-case || return

    for method in POST PUT PATCH DELETE; do
        evidence="$BENCH_CONTEXT/health-${method,,}"
        method_status=$(http -H 'Accept-Encoding: identity' -X "$method" -w '%{http_code}' \
            -D "$evidence.headers" -o "$evidence.body" "$url/health") || return
        printf '%s\n' "$method_status" > "$evidence.status"
        case "$method:$method_status" in
            *:404|*:405|PUT:501|PATCH:501|DELETE:501) ;;
            *)
                printf '%s /health with identity encoding expected an unsupported-route response, got HTTP %s.\n' \
                    "$method" "$method_status" >&2
                return 1
                ;;
        esac
    done
}

start_adapter() {
    local readiness_probe=${1:-events}
    local launch_time health_time ready_time deadline status fixture_base cpu_ticks peak_rss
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
        status=$(http -H 'Content-Type: application/json' --data-binary "@$BENCH_CONTEXT/ready-request.json" \
            -o "$BENCH_CONTEXT/ready-response.json" -w '%{http_code}' "$(base_url)/events")
        ready_time=$(uptime_s)
        [[ $status == 200 ]]
        jq -e --argjson idSum "$((8 * fixture_base + 28))" \
            '. == {accepted:8,clicks:4,durationMsTotal:28,idSum:$idSum,noteBytes:56}' \
            "$BENCH_CONTEXT/ready-response.json" >/dev/null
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
