Include ./service.sh

health_requests_on_one_connection() {
    local url nonce query name
    local -a request=(-H 'Accept-Encoding: identity' -w '%{http_code} %{num_connects}\n')
    url=$(base_url) || return
    nonce=$(od -An -N16 -tx1 /dev/urandom | tr -d '[:space:]')
    query="/health?${nonce:0:16}=${nonce:16}"
    printf '%s\n' "$query" > "$BENCH_CONTEXT/health-query.path"

    http "${request[@]}" -H 'Accept:' \
        -D "$BENCH_CONTEXT/health-first.headers" -o "$BENCH_CONTEXT/health-first.body" "$url/health" \
        --next "${http_options[@]}" "${request[@]}" -H 'Accept: */*' \
        -D "$BENCH_CONTEXT/health-second.headers" -o "$BENCH_CONTEXT/health-second.body" "$url/health" \
        --next "${http_options[@]}" "${request[@]}" -H 'Accept: text/plain' \
        -D "$BENCH_CONTEXT/health-query.headers" -o "$BENCH_CONTEXT/health-query.body" "$url$query" \
        --next "${http_options[@]}" "${request[@]}" -H 'Accept:' \
        -o "$BENCH_CONTEXT/health-miss.body" "$url/health-$nonce" \
        --next "${http_options[@]}" "${request[@]}" -H 'Accept:' \
        -D "$BENCH_CONTEXT/health-again.headers" -o "$BENCH_CONTEXT/health-again.body" "$url/health" \
        --next "${http_options[@]}" "${request[@]}" -H 'Accept:' -X POST \
        -o "$BENCH_CONTEXT/health-reused-post.body" "$url/health" \
        > "$BENCH_CONTEXT/health-repeated.status" || return

    for name in first second query again; do
        if ! cmp -s "$BENCH_CONTEXT/health-$name.body" <(printf 'ok\n') ||
            ! health_headers_valid "$BENCH_CONTEXT/health-$name.headers"; then
            printf 'Unexpected health body or headers for the %s probe.\n' "$name" >&2
            return 1
        fi
    done
    cat "$BENCH_CONTEXT/health-repeated.status"
}

health_status() {
    local method=$1 route=$2 name=$3 status
    local evidence="$BENCH_CONTEXT/health-$name"
    printf '%s\n' "$route" > "$evidence.path"
    status=$(http -H 'Accept-Encoding: identity' -X "$method" -w '%{http_code}' \
        -D "$evidence.headers" -o "$evidence.body" "$(base_url)$route") || return
    printf '%s\n' "$status" > "$evidence.status"
    printf '%s\n' "$status"
}

unregistered_health_status() {
    local route=$1 name=$2 nonce
    nonce=$(od -An -N16 -tx1 /dev/urandom | tr -d '[:space:]')
    route=${route//NONCE/${nonce:0:16}}
    route=${route//CHILD/${nonce:16}}
    health_status GET "$route" "$name"
}

one_of_statuses() {
    local actual expected
    read -r actual
    for expected; do
        [[ $actual == "$expected" ]] && return 0
    done
    return 1
}

Describe 'Healthcheck routing over HTTP/1.1'
    BeforeAll 'start_conformance_service start-health'
    AfterAll 'stop_conformance_service'

    It 'routes each path and method after a successful health GET on the same connection'
        # curl reports the status and number of newly opened connections for every request.
        When call health_requests_on_one_connection
        The status should be success
        The output should match pattern $'200 1\n200 0\n200 0\n404 0\n200 0\n40[45] 0'
    End

    Describe 'Unregistered health-like paths'
        Parameters
            'a generated sibling' '/health-NONCE' miss
            'a generated child' '/health/NONCE' descendant
            'a generated nested child' '/health/NONCE/CHILD' nested-descendant
            'a health leaf under an unregistered parent' '/NONCE/health' nested-health
            'the mixed-case path' '/HEaltH' mixed-case
        End

        It "returns 404 for $1"
            When call unregistered_health_status "$2" "$3"
            The status should be success
            The output should equal 404
        End
    End

    Describe 'Unsupported methods on /health with empty request bodies'
        Parameters
            POST 404 405
            PUT 404 405 501
            PATCH 404 405 501
            DELETE 404 405 501
        End

        It "rejects $1 with an allowed status (${*:2})"
            When call health_status "$1" /health "${1,,}"
            The status should be success
            The output should satisfy one_of_statuses "${@:2}"
        End
    End
End
