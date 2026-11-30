#!/usr/bin/env bash
set -Eeuo pipefail

here=${BASH_SOURCE[0]%/*}
source "$here/../lifecycle.sh"
source "$here/../fixtures.sh"
source "$here/../catalog.sh"

evidence="${BENCH_COMPLETE_ROUTES_EVIDENCE:-$BENCH_CONTEXT/complete-routes}"
mkdir -p -- "$evidence"
url=$(base_url)
nonce=${2:-$(openssl rand -hex 16)}
document="routes-$nonce"
route=health
report_failure() {
    if [[ $route == ws ]]; then
        probe_failure "complete application /$route" "$sent" "$expected" \
            "$(probe_preview "$evidence/ws.log")" "$evidence" || :
    else
        http_probe_failure "complete application /$route" "$sent" "$expected" "$actual" \
            "$evidence/$route.headers" "$evidence/$route.body" "$evidence" "$body_kind" || :
    fi
}
trap report_failure ERR

request() {
    local path=$1 status=$2
    shift 2
    actual=$(http -H 'Accept-Encoding: identity' -H 'Expect:' -D "$evidence/$route.headers" \
        -o "$evidence/$route.body" -w '%{http_code}' "$@" "$url$path") || return
    printf '%s\n' "$actual" > "$evidence/$route.status"
    [[ $actual == "$status" ]]
}

check_json() {
    json_response_valid "$evidence/$route.headers" "$evidence/$route.body" "$1"
}

check_health() {
    sent='GET /health'
    expected='HTTP 200, Content-Type: text/plain; charset=utf-8, Cache-Control: no-store, no Content-Encoding, body "ok\n"'
    request /health 200
    health_headers_valid "$evidence/health.headers"
    cmp -- "$evidence/health.body" <(printf 'ok\n')
}

check_events() {
    local batch receipt
    sent='POST /events with application/json (request and receipt in events.tsv)'
    prepare_json_corpus "$evidence/events.tsv" "$nonce" 8 8 0
    IFS=$'\t' read -r batch receipt < "$evidence/events.tsv"
    expected="HTTP 200 and JSON receipt $receipt"
    request /events 200 -H 'Content-Type: application/json' --data-binary "$batch"
    check_json "$receipt"
}

check_uploads() {
    local digest receipt
    sent="POST /uploads with documentId=$document and file sample.bin from upload.input (application/octet-stream)"
    printf '%s' "$nonce" > "$evidence/upload.input"
    digest=$(sha256sum < "$evidence/upload.input")
    receipt="{\"id\":\"$document\",\"bytes\":32,\"sha256\":\"${digest%% *}\"}"
    expected="HTTP 201 and JSON receipt $receipt; matching file uploads/$document.bin"
    request /uploads 201 --form-string "documentId=$document" \
        --form 'file=@-;filename=sample.bin;type=application/octet-stream' < "$evidence/upload.input"
    check_json "$receipt"
    cmp -- "$evidence/upload.input" "$BENCH_CONTEXT/uploads/$document.bin"
}

check_files() {
    local fixture="$BENCH_FIXTURE_DIR/files/doc-001.bin"
    sent='GET /files/doc-001.bin'
    if [[ -f $fixture && ! -L $fixture ]]; then
        body_kind=binary
        expected="HTTP 200, application/octet-stream, and $(wc -c < "$fixture") bytes matching $fixture"
        request /files/doc-001.bin 200
        response_headers_valid "$evidence/files.headers" 'application/octet-stream'
        cmp -- "$fixture" "$evidence/files.body"
    elif [[ -n ${BENCH_STARTUP_SIGNING_KEY_HEX:-} ]]; then
        expected="A regular startup download fixture at $fixture"
        sent='No request sent because the startup fixture was missing or was not a regular file'
        return 1
    else
        expected='HTTP 404 and {"error":"file_not_found"}'
        request /files/doc-001.bin 404
        check_json '{"error":"file_not_found"}'
    fi
}

check_catalog() {
    local fixture="$BENCH_FIXTURE_DIR/catalog.json" catalog_page id path='/catalog?category=books&page=1&size=1'
    sent='GET /catalog?category=books&page=1&size=1'
    catalog_page=$(expected_catalog_page "$fixture" books 1 1)
    expected="HTTP 200 and JSON page $catalog_page"
    if [[ -n ${BENCH_STARTUP_SIGNING_KEY_HEX:-} ]]; then
        id=$(jq -er '.items[0].id' <<< "$catalog_page")
        # A first lookup must use the index built before health readiness.
        with_changed_catalog_price "$fixture" "$id" request "$path" 200
    else
        request "$path" 200
    fi
    check_catalog_response "$evidence/catalog" "$catalog_page"
}

check_webhooks() {
    local key=${BENCH_STARTUP_SIGNING_KEY_HEX:-} signature receipt
    sent='POST /webhooks with webhook.input and its HMAC signature'
    printf '{"eventId":"%s","kind":"document.uploaded","documentId":"%s","detail":"created"}' \
        "$document" "$document" > "$evidence/webhook.input"
    if [[ -z $key ]]; then
        key=$(od -An -v -tx1 "$BENCH_FIXTURE_DIR/signing-key" | tr -d '[:space:]')
    fi
    signature=$(openssl dgst -sha256 -mac HMAC -macopt "hexkey:$key" -r "$evidence/webhook.input")
    receipt="{\"accepted\":true,\"eventId\":\"$document\"}"
    expected="HTTP 200 and JSON acknowledgment $receipt"
    request /webhooks 200 -H 'Content-Type: application/json' -H "X-Benchmark-Signature: sha256=${signature%% *}" \
        --data-binary "@$evidence/webhook.input"
    check_json "$receipt"
}

check_ws() {
    local port room="routes-${nonce:0:16}"
    sent="GET /ws with Upgrade: websocket, then {\"type\":\"subscribe\",\"room\":\"$room\"}"
    expected="HTTP 101 and {\"type\":\"subscribed\",\"room\":\"$room\"}"
    read -r port < "$BENCH_CONTEXT/port"
    python3 -I "$here/websocket_transport.py" subscribe "$port" "$room" > "$evidence/ws.log" 2>&1
}

# The standalone postflight checks every route. ShellSpec can select one on the same instance.
routes=(health events uploads files catalog webhooks ws)
if (( $# )); then
    case "$1" in
        health|events|uploads|files|catalog|webhooks|ws) routes=("$1") ;;
        *) printf 'Unknown application route: %s\n' "$1" >&2; exit 2 ;;
    esac
fi
for route in "${routes[@]}"; do
    sent='No request sent yet' expected='Probe setup to succeed' actual='' body_kind=text
    "check_$route"
done
