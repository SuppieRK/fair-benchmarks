Include ./service.sh

health_requests_on_one_connection() {
    local url nonce query
    local -a request_options=(-H 'Accept-Encoding: identity' -w '%{http_code} %{num_connects}\n')
    url=$(base_url) || return
    nonce=$(od -An -N16 -tx1 /dev/urandom | tr -d '[:space:]')
    query="/health?${nonce:0:16}=${nonce:16}"
    printf '%s\n' "$query" > "$BENCH_CONTEXT/health-query.path"
    printf '/health-%s\n' "$nonce" > "$BENCH_CONTEXT/health-reused-miss.path"

    # ShellSpec's Include loads http_options through service.sh.
    # shellcheck disable=SC2154
    http "${request_options[@]}" -H 'Accept:' \
        -D "$BENCH_CONTEXT/health-first.headers" -o "$BENCH_CONTEXT/health-first.body" "$url/health" \
        --next "${http_options[@]}" "${request_options[@]}" -H 'Accept: */*' \
        -D "$BENCH_CONTEXT/health-second.headers" -o "$BENCH_CONTEXT/health-second.body" "$url/health" \
        --next "${http_options[@]}" "${request_options[@]}" -H 'Accept: text/plain' \
        -D "$BENCH_CONTEXT/health-query.headers" -o "$BENCH_CONTEXT/health-query.body" "$url$query" \
        --next "${http_options[@]}" "${request_options[@]}" -H 'Accept:' \
        -D "$BENCH_CONTEXT/health-reused-miss.headers" -o "$BENCH_CONTEXT/health-reused-miss.body" "$url/health-$nonce" \
        --next "${http_options[@]}" "${request_options[@]}" -H 'Accept:' \
        -D "$BENCH_CONTEXT/health-again.headers" -o "$BENCH_CONTEXT/health-again.body" "$url/health" \
        --next "${http_options[@]}" "${request_options[@]}" -H 'Accept:' -X POST \
        -D "$BENCH_CONTEXT/health-reused-post.headers" -o "$BENCH_CONTEXT/health-reused-post.body" "$url/health" \
        > "$BENCH_CONTEXT/health-repeated.status" ||
        probe_failure 'health on a reused connection' "Six requests beginning with GET $url/health" \
            'All six HTTP responses' 'curl failed; see its error and the captured responses' "$BENCH_CONTEXT"
}

health_response_on_connection() {
    local name=$1 line=$2 protocol=$3 request=$4 prefix="$BENCH_CONTEXT/health-$1" actual expected
    if [[ -f $prefix.path ]]; then request="$request ($(cat -- "$prefix.path"))"; fi
    if [[ $name == reused-post ]]; then
        actual=$(tail -n "+$line" "$BENCH_CONTEXT/health-repeated.status")
    else
        actual=$(sed -n "${line}p" "$BENCH_CONTEXT/health-repeated.status")
    fi
    expected="HTTP status and new connections matching '$protocol'"
    if [[ $protocol == '200 '* ]]; then
        expected+='; body "ok\n", text/plain; charset=utf-8, Cache-Control: no-store, and no Content-Encoding'
        if ! cmp -s "$prefix.body" <(printf 'ok\n') || ! health_headers_valid "$prefix.headers"; then
            http_probe_failure "health/$name" "$request" "$expected" "$actual (status and new connections)" \
                "$prefix.headers" "$prefix.body" "$BENCH_CONTEXT"
            return 1
        fi
    fi
    # The reused POST permits either 404 or 405 via the supplied glob.
    # shellcheck disable=SC2053
    if [[ $actual != $protocol ]]; then
        http_probe_failure "health/$name" "$request" "$expected" "$actual (status and new connections)" \
            "$prefix.headers" "$prefix.body" "$BENCH_CONTEXT"
    fi
}

health_status() {
    local method=$1 route=$2 name=$3 status
    shift 3
    local evidence="$BENCH_CONTEXT/health-$name"
    printf '%s\n' "$route" > "$evidence.path"
    status=$(http -H 'Accept-Encoding: identity' -X "$method" -w '%{http_code}' \
        -D "$evidence.headers" -o "$evidence.body" "$(base_url)$route") || status="${status:-unavailable} (curl failed)"
    printf '%s\n' "$status" > "$evidence.status"
    if ! one_of_statuses "$status" "$@"; then
        http_probe_failure "health/$name" "$method $route" "HTTP status in [$*]" "$status" \
            "$evidence.headers" "$evidence.body" "$BENCH_CONTEXT"
    fi
}

unregistered_health_status() {
    local route=$1 name=$2 nonce
    nonce=$(od -An -N16 -tx1 /dev/urandom | tr -d '[:space:]')
    route=${route//NONCE/${nonce:0:16}}
    route=${route//CHILD/${nonce:16}}
    health_status GET "$route" "$name" 404
}

one_of_statuses() {
    local actual=$1 expected
    shift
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
                'the first GET without Accept' first 1 1 'GET /health without Accept'
                'the repeated GET accepting any media type' second 2 0 'GET /health with Accept: */*'
                'the GET with a fresh query accepting text/plain' query 3 0 'GET with Accept: text/plain'
                'the GET after the missing path' again 5 0 'GET /health after the missing path'
            End

            Example "Then $1 returns the ok line and health headers with status 200 and $4 new connections"
                When call health_response_on_connection "$2" "$3" "200 $4" "$5"
                The status should be success
            End
        End

        Example 'Then the missing path returns 404 on the original connection'
            When call health_response_on_connection reused-miss 4 '404 0' 'GET the generated missing path on the reused connection'
            The status should be success
        End

        Example 'Then POST returns 404 or 405 as the sixth and final response on the original connection'
            When call health_response_on_connection reused-post 6 '40[45] 0' 'POST /health on the reused connection'
            The status should be success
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
            When call health_status "$1" /health "${1,,}" "${@:2}"
            The status should be success
        End
    End
End
