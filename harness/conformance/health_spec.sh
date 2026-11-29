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

Describe 'Given an HTTP/1.1 service with a GET /health route'
    BeforeAll 'start_conformance_service start-health'
    AfterAll 'stop_conformance_service'

    Context 'When a client requests /health with and without a query, then tries a missing path and a POST on the same connection'
        Example 'Then the health GETs return 200 with an "ok" line, the missing path returns 404 and the POST returns 404 or 405'
            # curl reports the status and number of newly opened connections for every request.
            When call health_requests_on_one_connection
            The status should be success
            The output should match pattern $'200 1\n200 0\n200 0\n404 0\n200 0\n40[45] 0'
        End
    End

    Context 'When a client requests an unregistered path resembling /health'
        Parameters
            'a generated sibling' '/health-NONCE' miss
            'a generated child' '/health/NONCE' descendant
            'a generated nested child' '/health/NONCE/CHILD' nested-descendant
            'a health leaf under an unregistered parent' '/NONCE/health' nested-health
            'the mixed-case spelling /HEaltH' '/HEaltH' mixed-case
        End

        Example "Then a GET for $1 returns 404"
            When call unregistered_health_status "$2" "$3"
            The status should be success
            The output should equal 404
        End
    End

    Context 'When a client sends an empty request body to /health using an unsupported method'
        Parameters
            POST 404 405
            PUT 404 405 501
            PATCH 404 405 501
            DELETE 404 405 501
        End

        Example "Then $1 is rejected with one of these HTTP statuses (${*:2})"
            When call health_status "$1" /health "${1,,}"
            The status should be success
            The output should satisfy one_of_statuses "${@:2}"
        End
    End
End
