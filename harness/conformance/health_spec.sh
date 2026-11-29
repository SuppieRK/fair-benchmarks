Include ./service.sh

health_requests_on_one_connection() {
    local url nonce query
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
        > "$BENCH_CONTEXT/health-repeated.status"
}

health_response_on_connection() {
    local name=$1 line=$2
    cmp -s "$BENCH_CONTEXT/health-$name.body" <(printf 'ok\n') &&
        health_headers_valid "$BENCH_CONTEXT/health-$name.headers" &&
        sed -n "${line}p" "$BENCH_CONTEXT/health-repeated.status"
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
        BeforeAll 'health_requests_on_one_connection'

        Context 'When the client sends a health GET'
            Parameters
                'the first GET without Accept' first 1 1
                'the repeated GET accepting any media type' second 2 0
                'the GET with a fresh query accepting text/plain' query 3 0
                'the GET after the missing path' again 5 0
            End

            Example "Then $1 returns the ok line and health headers with status 200 and $4 new connections"
                When call health_response_on_connection "$2" "$3"
                The status should be success
                The output should equal "200 $4"
            End
        End

        Example 'Then the missing path returns 404 on the original connection'
            When call sed -n '4p' "$BENCH_CONTEXT/health-repeated.status"
            The output should equal '404 0'
        End

        Example 'Then POST returns 404 or 405 as the sixth and final response on the original connection'
            When call tail -n +6 "$BENCH_CONTEXT/health-repeated.status"
            The output should match pattern '40[45] 0'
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
